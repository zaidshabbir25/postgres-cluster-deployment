#!/usr/bin/env python3
"""Deployment mode 2: build PostgreSQL and Spock from source.

Spock needs core patches, so the order is not negotiable — the PostgreSQL tree
must be patched from `spock/patches/<major>/` *before* it is configured, and
Spock itself is then built with USE_PGXS against the resulting install. A
Spock built against an unpatched server compiles and then fails at load time.

Patroni and etcd are deliberately not built here. Patroni is a Python
application (installed into its own venv, so it cannot break the system
interpreter) and etcd ships official static binaries. Neither benefits from a
source build, and pulling in a Go toolchain to get etcd would double the
prerequisites.
"""

import re
import shlex
import time

from aspects.ssh_executor import CommandFailed

from aspects import (etcd_management, package_management, pg_server_management,
                     platform_detect, service_management)

BUILD_ROOT = "/opt/pgedge/build"
INSTALL_ROOT = "/opt/pgedge"
PATRONI_VENV = "/opt/pgedge/patroni-venv"

PG_SOURCE_URL = "https://ftp.postgresql.org/pub/source/v{version}/postgresql-{version}.tar.bz2"
PG_SOURCE_INDEX = "https://ftp.postgresql.org/pub/source/"
# The Spock remote is no longer a constant here: it resolves through
# aspects/repositories.repo_for("spock"), which honours
# configuration/repository.json (a private mirror or pgEdge/spock-priv).
ETCD_RELEASE_URL = (
    "https://github.com/etcd-io/etcd/releases/download/v{version}/"
    "etcd-v{version}-linux-{arch}.tar.gz"
)

DEFAULT_ETCD_VERSION = "3.5.17"

# Which Spock branch a major is developed on. Spock 5 has a stable branch of
# its own; 6 is still what main carries. Building spock50 from main would
# compile Spock 6 sources against a cluster expecting Spock 5.
SPOCK_BRANCH_BY_MAJOR = {"50": "v5_STABLE", "60": "main"}
FALLBACK_SPOCK_BRANCH = "main"


def default_spock_branch(spock_major):
    """The branch to build a given Spock major from."""
    return SPOCK_BRANCH_BY_MAJOR.get(str(spock_major), FALLBACK_SPOCK_BRANCH)


def make_reachable(executor, path, node=None):
    """Let the database user read and run what root just installed.

    Everything here is installed by root, and a hardened image with a 0077
    umask leaves /opt/pgedge and anything created under it unreadable to anyone
    else. Patroni and PostgreSQL both run as the database user, so they fail at
    exec with "bad interpreter: Permission denied".

    Three passes, because one is not enough:
      * every directory from INSTALL_ROOT down needs +x to be traversable —
        `chmod -R a+rX` covers the tree but not the ancestors above it;
      * `-R` skips symlinks, so a venv interpreter that is a link to a file
        inside the tree would keep its mode;
      * these run with `run`, not `try_run`: a chmod that fails silently here
        is the difference between a working deployment and one that dies six
        steps later.
    """
    quoted = shlex.quote(path)
    executor.run(f"chmod a+rx {shlex.quote(INSTALL_ROOT)}", node=node,
                 message=f"make {INSTALL_ROOT} traversable")
    executor.run(f"chmod -R a+rX {quoted}", node=node,
                 message=f"make {path} readable")
    # Directories explicitly: a+rX only adds x to a directory, but an empty
    # tree walked by find is cheap insurance against a stray 0700.
    executor.run(f"find {quoted} -type d -exec chmod a+rx {{}} +", node=node,
                 message=f"make {path} directories traversable")
    return path


def make_venv_reachable(executor, venv, node=None):
    """make_reachable, plus the interpreter the venv's scripts point at.

    A venv's bin/python3 is usually a symlink, and `chmod -R` does not follow
    symlinks. When the target lives inside the install tree it needs the same
    treatment as the rest; when it is the system interpreter it is already
    world-executable and is left alone.
    """
    make_reachable(executor, venv, node=node)
    _, target = executor.try_run(
        f"readlink -f {shlex.quote(venv)}/bin/python3 2>/dev/null", node=node
    )
    target = (target or "").strip().splitlines()
    target = target[-1].strip() if target else ""
    if target.startswith(INSTALL_ROOT):
        executor.try_run(f"chmod a+rx {shlex.quote(target)}", node=node)
    return venv


#: Where a host keeps the output of its compiles. One file per build run,
#: appended step by step, so a failure is read from the step that failed and
#: a success leaves the whole thing for the record.
BUILD_LOG = f"{BUILD_ROOT}/build.log"

#: How often, in seconds, a running compile reports what it is doing.
PROGRESS_INTERVAL = 60


def start_build_log(executor, node=None, title=""):
    """Begin a fresh build log on the host, with a line saying what for."""
    executor.run(f"mkdir -p {BUILD_ROOT}", node=node)
    executor.run(
        f"rm -f {BUILD_LOG} && printf '%s\\n' {shlex.quote(f'# {title}')} "
        f"> {BUILD_LOG}", node=node, message="start build log")
    return BUILD_LOG


def run_logged(executor, command, message, node=None, timeout=3600,
               run_logger=None, log=BUILD_LOG, interval=None):
    """Run a long compile on the host, its output into the build log, with a
    progress line here every so often.

    A `make` over SSH used to be one blocking call: nothing on the console
    for twenty minutes, then a megabyte of output into the node transcript.
    Instead the command is started in the background on the host writing to
    `log`, and this side polls — is it still running, what was its last
    line — and prints that at intervals, so a long build is distinguishable
    from a hung one. When it finishes the exit code is read from a status
    file written beside the log; a non-zero one raises CommandFailed with
    the tail of the log, exactly as the blocking call did.
    """
    interval = interval or PROGRESS_INTERVAL
    status = f"{log}.status"
    tag = f"==== {message} ===="
    # Run in a subshell so its exit code is the command's, then publish the
    # code by rename: a reader never sees an empty status file.
    wrapped = (f"( {command} ) >> {log} 2>&1; "
               f"echo $? > {status}.tmp && mv {status}.tmp {status}")
    executor.run(
        f"rm -f {shlex.quote(status)} && "
        f"printf '\\n%s\\n' {shlex.quote(tag)} >> {shlex.quote(log)} && "
        f"nohup bash -c {shlex.quote(wrapped)} >/dev/null 2>&1 &",
        node=node, message=f"start: {message}")

    started = time.monotonic()
    while True:
        done, text = executor.try_run(
            f"test -f {shlex.quote(status)} && cat {shlex.quote(status)}",
            node=node)
        if done:
            code = int(text.strip() or 0)
            break
        elapsed = int(time.monotonic() - started)
        if elapsed > timeout:
            executor.try_run(
                f"pkill -f {service_management.process_pattern(command[:60])}",
                node=node)
            raise TimeoutError(
                f"[{getattr(executor, 'host', node)}] {message} still running "
                f"after {timeout}s; see {log} on the host")
        time.sleep(interval)
        if run_logger:
            _, last = executor.try_run(
                f"tail -n 1 {shlex.quote(log)} 2>/dev/null | cut -c1-110",
                node=node)
            run_logger.info(f"    {node}: {message} … {elapsed // 60}m"
                            f"{elapsed % 60:02d}s  {last.strip()}")

    duration = time.monotonic() - started
    if code != 0:
        _, tail = executor.try_run(f"tail -n 60 {shlex.quote(log)}", node=node)
        raise CommandFailed(getattr(executor, "host", node), message, code,
                            f"(last 60 lines of {log})\n{tail}")
    if run_logger:
        run_logger.info(f"    {node}: {message} done in "
                        f"{int(duration) // 60}m{int(duration) % 60:02d}s")
    return code


def fetch_build_log(executor, run_logger, node=None, log=BUILD_LOG):
    """Copy the host's build log into the run's log directory, as
    `<node>-build.log`, so it is beside deploy.log afterwards."""
    if run_logger is None:
        return None
    ok, text = executor.try_run(f"cat {shlex.quote(log)}", node=node)
    if not ok:
        return None
    path = run_logger.root / f"{node}-build.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        # The copy is a convenience; the log is still on the host.
        return None
    return str(path)


def install_dir(pg_major):
    return f"{INSTALL_ROOT}/pg{pg_major}"


def bin_dir(pg_major):
    return f"{install_dir(pg_major)}/bin"


def install_build_dependencies(executor, family, node=None):
    """Install the toolchain and headers PostgreSQL's configure looks for."""
    packages = platform_detect.build_dependencies(family)
    installed, failures = package_management.install(
        executor, family, packages, node=node, allow_missing=True
    )
    if failures:
        names = ", ".join(name for name, _ in failures)
        # configure will name whatever is genuinely missing; some of these
        # packages simply do not exist on every image.
        return installed, f"unavailable build packages: {names}"
    return installed, f"{len(installed)} build packages installed"


def ensure_postgres_user(executor, db_user, family, node=None):
    """Create the postgres OS account when no package has made one."""
    home = platform_detect.pg_home(family)
    executor.try_run(
        f"id {shlex.quote(db_user)} >/dev/null 2>&1 || "
        f"useradd --system --home-dir {shlex.quote(home)} --create-home "
        f"--shell /bin/bash {shlex.quote(db_user)}",
        node=node,
    )
    executor.run(f"mkdir -p {shlex.quote(home)}", node=node)
    executor.run(f"chown -R {db_user}:{db_user} {shlex.quote(home)}", node=node)
    return home


def parse_source_index(html, pg_major=""):
    """Versions published on the PostgreSQL source mirror, newest last.

    The index is a directory listing of vNN.N and vNNbetaN entries; a major
    that has not reached release yet has only pre-releases, which is why
    asking for 19.0 today gets a 404 while 19beta3 is right there.
    """
    found = set()
    for match in re.finditer(r'v(\d+(?:\.\d+|beta\d+|rc\d+)?)/', html or ""):
        version = match.group(1)
        if not pg_major or pg_server_management.major_of(version) == str(pg_major):
            found.add(version)
    return sorted(found, key=pg_server_management.version_key)


def published_versions(executor, pg_major, node=None):
    """Ask the mirror which versions of a major exist. [] if it cannot say."""
    ok, output = executor.try_run(
        f"curl -fsSL --max-time 30 {shlex.quote(PG_SOURCE_INDEX)}", node=node
    )
    return parse_source_index(output, pg_major) if ok else []


def fetch_postgres_source(executor, pg_version, node=None):
    """Download and unpack the PostgreSQL tarball. Returns the source dir."""
    tarball = f"postgresql-{pg_version}.tar.bz2"
    source_dir = f"{BUILD_ROOT}/postgresql-{pg_version}"
    url = PG_SOURCE_URL.format(version=pg_version)

    # Checked before the download so the failure names the versions that do
    # exist, rather than surfacing as curl's bare 404 after the build has
    # already installed its toolchain.
    exists, _ = executor.try_run(
        f"curl -fsI --max-time 30 {shlex.quote(url)} >/dev/null", node=node
    )
    if not exists:
        major = pg_server_management.major_of(pg_version)
        available = published_versions(executor, major, node=node)
        raise RuntimeError(
            f"PostgreSQL {pg_version} is not published at {url}."
            + (f" Available for {major}: {', '.join(available)} — the newest is "
               f"{available[-1]}." if available else
               f" The mirror lists nothing for {major}; check the version.")
        )

    executor.run(f"mkdir -p {BUILD_ROOT}", node=node)
    executor.run(
        f"cd {BUILD_ROOT} && "
        f"if [ ! -f {tarball} ]; then curl -fL -o {tarball} {shlex.quote(url)}; fi",
        node=node, message=f"download PostgreSQL {pg_version} source",
    )
    executor.run(
        f"cd {BUILD_ROOT} && rm -rf {shlex.quote(source_dir)} && tar xjf {tarball}",
        node=node, message="extract PostgreSQL source",
    )
    return source_dir


def fetch_spock_source(executor, branch="main", node=None):
    """Clone Spock at a branch or tag. Returns the checkout dir."""
    from aspects import repositories
    spock_repo = repositories.repo_for("spock")
    spock_dir = f"{BUILD_ROOT}/spock"
    executor.run(f"mkdir -p {BUILD_ROOT}", node=node)
    executor.run(f"rm -rf {shlex.quote(spock_dir)}", node=node)
    executor.run(
        f"git clone --branch {shlex.quote(branch)} --depth 1 "
        f"{shlex.quote(spock_repo)} {shlex.quote(spock_dir)}",
        node=node, message=f"clone spock@{branch}",
    )
    _, revision = executor.try_run(
        f"git -C {shlex.quote(spock_dir)} rev-parse --short HEAD", node=node
    )
    return spock_dir, revision.strip()


def fetch_spock_ref(executor, ref, node=None, checkout_dir=None):
    """Check out Spock at *any* ref: a branch, a tag, a commit, or a GitHub
    pull request as `pull/<N>/head`. Returns (dir, short_sha, describe).

    `git clone --branch` takes only branches and tags, which is why this is
    not fetch_spock_source: validating a pull request means building exactly
    the commit under review, and that is reachable only as `pull/N/head` — a
    ref `--branch` cannot name. Fetching the ref into a shallow clone of the
    default branch covers every form in one path, including a bare commit,
    which GitHub serves by hash.
    """
    from aspects import repositories
    spock_repo = repositories.repo_for("spock")
    spock_dir = checkout_dir or f"{BUILD_ROOT}/spock"
    ref = str(ref).strip()
    executor.run(f"mkdir -p {BUILD_ROOT}", node=node)
    executor.run(f"rm -rf {shlex.quote(spock_dir)}", node=node)
    executor.run(
        f"git clone --depth 1 {shlex.quote(spock_repo)} "
        f"{shlex.quote(spock_dir)}",
        node=node, message="clone spock",
    )
    executor.run(
        f"git -C {shlex.quote(spock_dir)} fetch --depth 1 origin "
        f"{shlex.quote(ref)}",
        node=node, message=f"fetch spock ref {ref}",
    )
    executor.run(
        f"git -C {shlex.quote(spock_dir)} checkout -q FETCH_HEAD",
        node=node, message=f"checkout {ref}",
    )
    _, revision = executor.try_run(
        f"git -C {shlex.quote(spock_dir)} rev-parse --short HEAD", node=node
    )
    _, describe = executor.try_run(
        f"git -C {shlex.quote(spock_dir)} describe --tags --always 2>/dev/null",
        node=node,
    )
    return spock_dir, revision.strip(), describe.strip()


def build_spock_against(executor, spock_dir, bin_dir, node=None, jobs=None):
    """Build and install Spock via PGXS against whatever server `bin_dir` is.

    build_spock assumes the source-built prefix. A packaged cluster has its
    pg_config in /usr/pgsql-17/bin or /usr/lib/postgresql/17/bin instead, and
    its spock.so belongs wherever that pg_config says — so the module is
    verified under `pg_config --pkglibdir` rather than a guessed lib path.
    """
    jobs_flag = f"-j{jobs}" if jobs else "-j$(nproc)"
    env = f"PATH={shlex.quote(bin_dir)}:$PATH USE_PGXS=1"

    executor.try_run(f"cd {shlex.quote(spock_dir)} && {env} make clean", node=node)
    executor.run(
        f"cd {shlex.quote(spock_dir)} && {env} make {jobs_flag}",
        node=node, message="make spock", timeout=3600,
    )
    executor.run(
        f"cd {shlex.quote(spock_dir)} && {env} make install",
        node=node, message="make install spock", timeout=900,
    )

    _, pkglibdir = executor.try_run(
        f"{shlex.quote(bin_dir)}/pg_config --pkglibdir", node=node
    )
    module = f"{pkglibdir.strip() or '/unknown'}/spock.so"
    ok, _ = executor.try_run(f"test -f {shlex.quote(module)}", node=node)
    if not ok:
        raise RuntimeError(
            f"spock.so is missing at {module} after make install — the build "
            f"produced no loadable module for the server at {bin_dir}"
        )
    _, checksum = executor.try_run(
        f"md5sum {shlex.quote(module)} 2>/dev/null | cut -d' ' -f1", node=node
    )
    return module, checksum.strip()


def apply_spock_patches(executor, source_dir, spock_dir, pg_major, node=None):
    """Apply Spock's core patches to the PostgreSQL tree, in numeric order.

    Returns (count, detail). A branch with no patch directory for this major is
    a hard error, not an empty success: it means Spock does not support this
    PostgreSQL major and the resulting build would be silently broken.
    """
    patch_dir = f"{spock_dir}/patches/{pg_major}"
    ok, listing = executor.try_run(
        f"ls -1 {shlex.quote(patch_dir)}/*.patch "
        f"{shlex.quote(patch_dir)}/*.diff 2>/dev/null | sort -V", node=node
    )
    patches = [line.strip() for line in listing.splitlines() if line.strip()]

    if not patches:
        raise RuntimeError(
            f"No Spock patches found in {patch_dir}. This Spock branch does not "
            f"support PostgreSQL {pg_major} — pick a different branch or major."
        )

    for patch in patches:
        executor.run(
            f"cd {shlex.quote(source_dir)} && patch -p1 --forward < {shlex.quote(patch)}",
            node=node, message=f"apply {patch.rsplit('/', 1)[-1]}",
        )

    names = ", ".join(p.rsplit("/", 1)[-1] for p in patches)
    return len(patches), names


def build_postgresql(executor, source_dir, pg_major, node=None, jobs=None,
                     run_logger=None):
    """configure, make, make install — including contrib for dblink.

    Each step's output goes to the host's build log, with progress here."""
    prefix = install_dir(pg_major)
    jobs_flag = f"-j{jobs}" if jobs else "-j$(nproc)"
    src = shlex.quote(source_dir)

    steps = [
        ("configure PostgreSQL",
         f"cd {src} && ./configure --prefix={shlex.quote(prefix)} "
         f"--with-openssl --with-libxml --with-libxslt --with-icu "
         f"--enable-thread-safety", 1800),
        ("make PostgreSQL", f"cd {src} && make {jobs_flag}", 5400),
        ("make install PostgreSQL", f"cd {src} && make install", 1800),
        # zodan's cross-wiring runs through dblink, which lives in contrib.
        ("build and install contrib",
         f"cd {src}/contrib && make {jobs_flag} && make install", 3600),
    ]
    for message, command, timeout in steps:
        run_logged(executor, command, message, node=node, timeout=timeout,
                   run_logger=run_logger)
    make_reachable(executor, prefix, node=node)
    return prefix


def build_spock(executor, spock_dir, pg_major, node=None, jobs=None,
                run_logger=None):
    """Build Spock against the freshly installed server via PGXS."""
    prefix = install_dir(pg_major)
    jobs_flag = f"-j{jobs}" if jobs else "-j$(nproc)"
    env = f"PATH={prefix}/bin:$PATH USE_PGXS=1"
    src = shlex.quote(spock_dir)

    executor.try_run(f"cd {src} && {env} make clean", node=node)
    run_logged(executor, f"cd {src} && {env} make {jobs_flag}", "make spock",
               node=node, timeout=3600, run_logger=run_logger)
    run_logged(executor, f"cd {src} && {env} make install",
               "make install spock", node=node, timeout=900,
               run_logger=run_logger)

    ok, _ = executor.try_run(
        f"test -f {prefix}/lib/spock.so || test -f {prefix}/lib/postgresql/spock.so",
        node=node,
    )
    if not ok:
        raise RuntimeError(
            f"spock.so is missing under {prefix}/lib after make install — "
            f"the build produced no loadable module"
        )
    make_reachable(executor, prefix, node=node)
    return f"{prefix}/lib/spock.so"


def register_paths(executor, pg_major, node=None):
    """Put the built binaries on PATH and the libraries on the loader path."""
    prefix = install_dir(pg_major)
    executor.write_file(
        "/etc/profile.d/pgedge-source.sh",
        f"# Managed by pg-cluster-deployment\nexport PATH={prefix}/bin:$PATH\n",
        owner="root", mode="644", node=node,
    )
    executor.write_file(
        "/etc/ld.so.conf.d/pgedge-source.conf",
        f"{prefix}/lib\n", owner="root", mode="644", node=node,
    )
    executor.try_run("ldconfig", node=node)
    # Symlink the client tools so psql/pg_isready resolve without a login shell.
    for binary in ("psql", "pg_isready", "pg_config", "pg_basebackup", "pg_ctl",
                   "initdb", "pg_rewind", "pg_controldata"):
        executor.try_run(
            f"ln -sf {prefix}/bin/{binary} /usr/local/bin/{binary}", node=node
        )
    return prefix


def system_python(executor, node=None):
    """An interpreter every user on the host can reach.

    Never plain `python3`: a local deployment inherits this tool's own
    virtualenv, and a venv built from that one points its interpreter back
    into the checkout — a directory the database user cannot traverse.
    """
    for candidate in ("/usr/bin/python3", "/usr/local/bin/python3", "/bin/python3"):
        if executor.exists(candidate):
            return candidate
    found = executor.which("python3")
    if not found:
        raise RuntimeError(
            f"{executor.host}: no python3 on the host — Patroni needs one to "
            f"install into"
        )
    return found


def install_patroni_from_pip(executor, family, node=None):
    """Install Patroni into its own venv.

    A venv rather than a system pip install: Debian and RHEL both ship
    externally-managed interpreters now, and installing into them either fails
    outright or risks replacing distro-managed packages.
    """
    venv_package = "python3-venv" if family == "deb" else "python3-pip"
    package_management.install(executor, family, [venv_package], node=node,
                               allow_missing=True)

    python = system_python(executor, node=node)

    # A venv records the interpreter it was built from, as a symlink in its own
    # bin. One built from a python living somewhere the database user cannot
    # reach is unusable no matter what its own permissions say, so it is
    # replaced rather than reused.
    _, linked = executor.try_run(
        f"readlink {PATRONI_VENV}/bin/python3 2>/dev/null", node=node
    )
    linked = (linked or "").strip().splitlines()
    linked = linked[-1].strip() if linked else ""
    if linked and not linked.startswith(("/usr/", "/bin/", "/opt/pgedge/")):
        executor.try_run(f"rm -rf {PATRONI_VENV}", node=node)

    executor.run(f"{shlex.quote(python)} -m venv {PATRONI_VENV}", node=node,
                 message="create patroni venv")
    executor.run(
        f"{PATRONI_VENV}/bin/pip install --upgrade pip wheel",
        node=node, message="upgrade pip", timeout=900,
    )
    executor.run(
        f"{PATRONI_VENV}/bin/pip install 'patroni[etcd3]' psycopg2-binary",
        node=node, message="pip install patroni", timeout=1800,
    )
    for binary in ("patroni", "patronictl"):
        executor.run(
            f"ln -sf {PATRONI_VENV}/bin/{binary} /usr/local/bin/{binary}", node=node
        )
    # Patroni runs as the database user, so the venv — interpreter included —
    # has to be reachable by it, not just by root.
    make_venv_reachable(executor, PATRONI_VENV, node=node)

    _, version = executor.try_run(f"{PATRONI_VENV}/bin/patroni --version", node=node)
    return version.strip() or "patroni installed"


def install_etcd_from_release(executor, arch, version=DEFAULT_ETCD_VERSION, node=None):
    """Install the official etcd static binaries and a systemd unit."""
    etcd_arch = "arm64" if arch in ("aarch64", "arm64") else "amd64"
    url = ETCD_RELEASE_URL.format(version=version, arch=etcd_arch)
    tarball = f"/tmp/etcd-v{version}.tar.gz"

    executor.run(f"curl -fL -o {tarball} {shlex.quote(url)}", node=node,
                 message=f"download etcd {version} ({etcd_arch})", timeout=900)
    executor.run(
        f"tar xzf {tarball} -C /tmp && "
        f"install -m 0755 /tmp/etcd-v{version}-linux-{etcd_arch}/etcd /usr/bin/etcd && "
        f"install -m 0755 /tmp/etcd-v{version}-linux-{etcd_arch}/etcdctl /usr/bin/etcdctl && "
        f"rm -rf /tmp/etcd-v{version}-linux-{etcd_arch} {tarball}",
        node=node, message="install etcd binaries",
    )
    executor.try_run(
        "id etcd >/dev/null 2>&1 || "
        "useradd --system --home-dir /var/lib/etcd --shell /sbin/nologin etcd",
        node=node,
    )

    # Source mode always uses etcd's YAML config, on both families: this unit is
    # ours, so there is no packaged EnvironmentFile convention to match.
    config_path = etcd_management.config_path_for("yaml")
    unit = f"""# Managed by pg-cluster-deployment
[Unit]
Description=etcd key-value store
Documentation=https://etcd.io/docs/
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
User=etcd
Group=etcd
ExecStart=/usr/bin/etcd --config-file {config_path}
Restart=always
RestartSec=5
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
"""
    service_management.write_unit(executor, "etcd", unit, node=node)

    _, version_output = executor.try_run("etcd --version | head -1", node=node)
    return version_output.strip()


def register_library_path(executor, pg_major, node=None):
    """Put one major's libraries on the loader path, without disturbing others.

    A file per major: a host carrying two majors needs both lib directories
    known to ld.so, and the single shared file the first build wrote would
    otherwise be overwritten by the second.
    """
    prefix = install_dir(pg_major)
    executor.write_file(
        f"/etc/ld.so.conf.d/pgedge-source-pg{pg_major}.conf",
        f"{prefix}/lib\n", owner="root", mode="644", node=node,
    )
    executor.try_run("ldconfig", node=node)
    return prefix


def build_major(executor, host, plan, pg_version, spock_branch=None,
                run_logger=None):
    """Build one PostgreSQL major plus Spock, alongside anything already there.

    This is what lets a source-built cluster grow a node on a newer major: the
    same steps as a first build, minus the host-wide bits (PATH, client
    symlinks, Patroni, etcd) which belong to the cluster's own major and are
    already in place. Returns a details dict.

    Nothing about the existing installation is touched — a different major
    installs to its own prefix.
    """
    if not pg_server_management.is_exact_version(pg_version):
        raise ValueError(
            f"A source build needs one exact PostgreSQL version to fetch — "
            f"18.6, or 19beta3 for a major that has no release yet — got "
            f"{pg_version!r}."
        )

    spec = plan.source_build or {}
    spock_branch = (spock_branch or spec.get("spock_branch")
                    or default_spock_branch(plan.spock_major))
    jobs = spec.get("jobs")
    pg_major = pg_server_management.major_of(pg_version)   # "19beta3" -> "19"
    details = {"host": host.name, "pg_version": pg_version,
               "spock_branch": spock_branch}

    def say(message):
        if run_logger:
            run_logger.info(f"    {host.name}: {message}")

    _, message = install_build_dependencies(executor, host.family, node=host.name)
    say(message)
    ensure_postgres_user(executor, plan.db_user, host.family, node=host.name)
    start_build_log(executor, node=host.name,
                    title=f"PostgreSQL {pg_version} + Spock {spock_branch} on "
                          f"{host.name}")
    say(f"compile output goes to {BUILD_LOG} on the host; progress every "
        f"{PROGRESS_INTERVAL}s here")

    source_dir = fetch_postgres_source(executor, pg_version, node=host.name)
    spock_dir, revision = fetch_spock_source(executor, spock_branch, node=host.name)
    details["spock_revision"] = revision

    count, names = apply_spock_patches(executor, source_dir, spock_dir, pg_major,
                                       node=host.name)
    details["patches"] = names
    say(f"applied {count} Spock patch(es) for pg{pg_major} "
        f"from branch {spock_branch}")

    prefix = build_postgresql(executor, source_dir, pg_major, node=host.name,
                              jobs=jobs, run_logger=run_logger)
    details["prefix"] = prefix
    say(f"PostgreSQL {pg_version} installed to {prefix}")

    details["spock_module"] = build_spock(executor, spock_dir, pg_major,
                                          node=host.name, jobs=jobs,
                                          run_logger=run_logger)
    register_library_path(executor, pg_major, node=host.name)
    make_reachable(executor, prefix, node=host.name)
    details["build_log"] = fetch_build_log(executor, run_logger, node=host.name)
    if details["build_log"]:
        say(f"build log copied to {details['build_log']}")
    return details


def installed_spock_version(executor, bin_dir, node=None):
    """The Spock version already installed in a prefix, from its control file.

    Read *before* the node's server runs, so pg_extension is not available: the
    `default_version` in `<sharedir>/extension/spock.control` is the same value
    the server would load, and it reflects the `#define SPOCK_VERSION` compiled
    into whatever source last built this prefix. Returns "" when Spock is not
    installed there (no control file) or the prefix has no pg_config.
    """
    ok, sharedir = executor.try_run(
        f"{shlex.quote(bin_dir)}/pg_config --sharedir", node=node)
    if not ok or not sharedir.strip():
        return ""
    control = f"{sharedir.strip()}/extension/spock.control"
    ok, out = executor.try_run(
        f"grep -E '^[[:space:]]*default_version' {shlex.quote(control)} "
        f"2>/dev/null", node=node)
    if not ok or not out:
        return ""
    match = re.search(r"default_version\s*=\s*'([^']+)'", out)
    return match.group(1) if match else ""


def spock_major_label(version):
    """The spockNN major label for an x.y.z version: '5.1.0' -> '50', '6.0.0'
    -> '60'. Empty for an unparseable or empty version."""
    match = re.match(r"\s*(\d+)", version or "")
    return f"{match.group(1)}0" if match else ""


def rebuild_spock(executor, host, plan, pg_major, spock_branch,
                  run_logger=None):
    """Build Spock from a branch against a PostgreSQL that is already there.

    Only safe when no running node uses that prefix: spock.so is per prefix,
    so replacing it changes the Spock under every node sharing it. The caller
    is responsible for that check.
    """
    spec = plan.source_build or {}
    spock_dir, revision = fetch_spock_source(executor, spock_branch, node=host.name)
    start_build_log(executor, node=host.name,
                    title=f"Spock {spock_branch} on {host.name}")
    module = build_spock(executor, spock_dir, pg_major, node=host.name,
                         run_logger=run_logger,
                         jobs=spec.get("jobs"))
    make_reachable(executor, install_dir(pg_major), node=host.name)
    if run_logger:
        run_logger.info(f"    {host.name}: Spock rebuilt from {spock_branch} "
                        f"({revision[:12]}) for pg{pg_major}")
    return {"spock_branch": spock_branch, "spock_revision": revision,
            "spock_module": module}


def build_host(executor, host, plan, run_logger=None):
    """Run the whole source build on one host. Returns a details dict."""
    family = host.family
    details = {"host": host.name}

    spec = plan.source_build or {}
    pg_version = spec.get("pg_version") or plan.pg_version
    spock_branch = (spec.get("spock_branch")
                    or default_spock_branch(plan.spock_major))
    etcd_version = spec.get("etcd_version", DEFAULT_ETCD_VERSION)
    jobs = spec.get("jobs")

    if not pg_server_management.is_exact_version(pg_version):
        raise ValueError(
            f"A source build needs one exact PostgreSQL version to fetch — "
            f"17.11, or 19beta3 for a major that has no release yet — got "
            f"{pg_version!r}. Set source_build.pg_version or pass --pg-version."
        )

    _, message = install_build_dependencies(executor, family, node=host.name)
    details["dependencies"] = message
    if run_logger:
        run_logger.info(f"    {host.name}: {message}")

    ensure_postgres_user(executor, plan.db_user, family, node=host.name)
    start_build_log(executor, node=host.name,
                    title=f"PostgreSQL {pg_version} + Spock {spock_branch} on "
                          f"{host.name}")
    if run_logger:
        run_logger.info(f"    {host.name}: compile output goes to {BUILD_LOG} "
                        f"on the host; progress every {PROGRESS_INTERVAL}s here")

    source_dir = fetch_postgres_source(executor, pg_version, node=host.name)
    spock_dir, revision = fetch_spock_source(executor, spock_branch, node=host.name)
    details["spock_revision"] = revision

    count, names = apply_spock_patches(
        executor, source_dir, spock_dir, plan.pg_major, node=host.name
    )
    details["patches"] = names
    if run_logger:
        run_logger.info(f"    {host.name}: applied {count} Spock patch(es)")

    prefix = build_postgresql(executor, source_dir, plan.pg_major,
                              node=host.name, jobs=jobs, run_logger=run_logger)
    details["prefix"] = prefix
    if run_logger:
        run_logger.info(f"    {host.name}: PostgreSQL {pg_version} installed to {prefix}")

    details["spock_module"] = build_spock(executor, spock_dir, plan.pg_major,
                                          node=host.name, jobs=jobs,
                                          run_logger=run_logger)
    register_paths(executor, plan.pg_major, node=host.name)
    details["build_log"] = fetch_build_log(executor, run_logger, node=host.name)
    if run_logger and details["build_log"]:
        run_logger.info(f"    {host.name}: build log copied to {details['build_log']}")

    if getattr(plan, "uses_patroni", True):
        details["patroni"] = install_patroni_from_pip(executor, family,
                                                      node=host.name)
        details["etcd"] = install_etcd_from_release(
            executor, host.platform.get("arch", "x86_64"), etcd_version,
            node=host.name
        )
    return details
