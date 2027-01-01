#!/usr/bin/env python3
"""Optional pgEdge add-ons: lolor, snowflake and ACE.

All three are things a cluster may or may not want, and all three can arrive
two ways — from the pgEdge package repository, or built from a branch or tag of
their own GitHub repository. `--pg-extensions` selects them; the default is
none, and a cluster that asks for none never touches any of this.

They are not all the same kind of thing, and the differences are real:

  * **lolor** and **snowflake** are PGXS extensions. They are built into a
    particular PostgreSQL's prefix, so their package name carries the major
    version, and they are created inside a database with CREATE EXTENSION.
  * **ACE** is a Go command-line tool that talks to the cluster from outside
    it. It is version-independent — one `pgedge-ace` package for every
    PostgreSQL and both families — builds with `go build` rather than PGXS,
    installs a binary onto the host rather than into a database, and has
    nothing to create with CREATE EXTENSION.

What makes the two extensions more than "install a package" is that each
carries a GUC naming the node, and in a multi-master cluster those values must
differ:

  * `snowflake.node` (1–1023) is the node part of every generated id. Its
    default is deliberately invalid, so snowflake.nextval() raises until it is
    set, and two nodes sharing a value generate colliding ids with nothing to
    detect it.
  * `lolor.node` (1–15) does the same job for the low bits of large-object
    OIDs. Four bits is the whole range, so a lolor cluster tops out at 15
    Spock nodes.

So the id is assigned per Spock node, and a standby deliberately inherits its
leader's: a physical replica is a byte-for-byte copy, and when Patroni promotes
it, it has to keep generating ids as the node it replaced rather than as a new
one. Under Patroni that means the id lives in the scope's DCS configuration,
which every member renders; ALTER SYSTEM would reach the leader alone.

lolor must be in shared_preload_libraries — it refuses to be loaded on demand —
so selecting it costs one restart of every server. snowflake does not.
"""

import re
import shlex
import time
from dataclasses import dataclass

from aspects import package_management, pg_server_management, platform_detect

BUILD_ROOT = "/opt/pgedge/build"

MODE_PACKAGES = "packages"
MODE_SOURCE = "source"
VALID_MODES = (MODE_PACKAGES, MODE_SOURCE)

NONE_VALUES = ("", "none", "no", "off", "false")

# What a selection actually is. An extension lives inside a database and is
# tied to one PostgreSQL; a tool is a binary on the host and is tied to none.
KIND_EXTENSION = "extension"
KIND_TOOL = "tool"

# Where a built tool lands, and the Go toolchain used to build one.
TOOL_BIN_DIR = "/usr/local/bin"
GO_ROOT = "/usr/local/go"
#: The floor used only when a project's go.mod cannot be read — not a target.
#: What actually gets installed is whatever that file requires, so this does
#: not need chasing every time an upstream raises its minimum.
GO_VERSION = "1.26.10"
GO_RELEASE_URL = "https://go.dev/dl/go{version}.linux-{arch}.tar.gz"


@dataclass(frozen=True)
class ExtensionSpec:
    """One optional extension: where it comes from and what it needs."""

    name: str                      # the CREATE EXTENSION name, or the binary
    repo: str                      # git remote for a source build
    default_ref: str = "main"
    kind: str = KIND_EXTENSION
    package_name: str = ""         # fixed name, for something version-independent
    build_command: str = ""        # for a tool: what produces the binary
    binary: str = ""               # for a tool: the file it produces
    module: str = ""               # shared library defining the GUC; default: name
    preload: bool = False          # must be in shared_preload_libraries
    # True for a pgEdge product (named pgedge-<name>); False for an upstream one
    # such as PostGIS, which carries no pgedge- prefix and whose package names
    # the two families spell their own way (see package_templates).
    pgedge: bool = True
    # How a source build is driven. "pgxs" is the pgEdge extensions' plain
    # `make USE_PGXS=1`; "autotools" is PostGIS's ./autogen && ./configure &&
    # make, which has external dependencies (see build_deps).
    build_style: str = "pgxs"
    # Package name per family for a non-pgEdge extension, as ((family, template),
    # ...). Templates may use {major}, {series} and {series_compact}. Empty
    # falls back to the pgedge- scheme in package().
    package_templates: tuple = ()
    # Extra OS packages a source build needs, per family, as ((family, (pkg,
    # ...)), ...). PostGIS links GEOS/PROJ/GDAL; the pgEdge extensions need
    # nothing beyond the PostgreSQL toolchain.
    build_deps: tuple = ()
    # When set (e.g. "3.6"), the extension is pinned to that minor series: a
    # source build takes the newest in-series tag and refuses a ref outside it,
    # and the package name carries the series. Empty means unpinned.
    version_series: str = ""
    # Session GUCs to SET before CREATE EXTENSION, in the same session. For
    # lolor, allow_other_sessions: it refuses to be created while other
    # sessions are connected to the database (Patroni keeps some open), and
    # the setting lifts that guard for this one statement.
    create_session_gucs: tuple = ()
    guc: str = ""                  # per-node identity GUC, if it has one
    guc_max: int = 0
    min_pg_major: int = 0
    summary: str = ""

    @property
    def is_tool(self):
        return self.kind == KIND_TOOL

    @property
    def library(self):
        """The shared library to LOAD before its GUC can be set."""
        return self.module or self.name

    def package(self, family, pg_major):
        """The pgEdge package providing this, for one PostgreSQL major.

        An extension is built into a particular server's prefix, so its package
        name carries the major — and the two families spell that differently,
        neither derivable from the other: RHEL appends the major, Debian puts
        the server in the middle. A tool is independent of the server, so it is
        one package name everywhere and `pg_major` does not enter into it.
        """
        if self.package_name:
            return self.package_name
        templates = dict(self.package_templates)
        if templates:
            template = templates.get(family) or templates.get(
                "rhel" if family == "rhel" else "deb")
            if template:
                return template.format(
                    major=pg_major,
                    series=self.version_series,
                    series_compact=self.version_series.replace(".", ""),
                )
        if family == "rhel":
            return f"pgedge-{self.name}_{pg_major}"
        return f"pgedge-postgresql-{pg_major}-{self.name}"


CATALOG = {
    "lolor": ExtensionSpec(
        name="lolor",
        repo="https://github.com/pgEdge/lolor.git",
        # lolor refuses to be loaded on demand: CREATE EXTENSION, LOAD and any
        # call into it fail with 'must be loaded via "shared_preload_libraries"'.
        # The hook that protects large objects when the extension is dropped is
        # only in place in every backend when the library is preloaded.
        preload=True,
        create_session_gucs=(("lolor.allow_other_sessions", "on"),),
        guc="lolor.node",
        # Four low bits of every large-object OID lolor generates, so 1-15 and
        # no more. 0 means unset.
        guc_max=15,
        min_pg_major=16,
        summary="large objects that replicate — stores them in the lolor "
                "schema instead of the catalog, so Spock can carry them",
    ),
    "snowflake": ExtensionSpec(
        name="snowflake",
        repo="https://github.com/pgEdge/snowflake.git",
        guc="snowflake.node",
        guc_max=1023,
        summary="int8 sequences that embed a node id, so multi-master nodes "
                "cannot generate colliding keys",
    ),
    "ace": ExtensionSpec(
        name="ace",
        repo="https://github.com/pgEdge/ace.git",
        kind=KIND_TOOL,
        package_name="pgedge-ace",
        build_command="go build -o ace ./cmd/ace/",
        binary="ace",
        summary="the Active Consistency Engine — compares nodes and repairs "
                "the differences; a command-line tool, not an in-database "
                "extension",
    ),
    "postgis": ExtensionSpec(
        name="postgis",
        repo="https://github.com/postgis/postgis.git",
        # Upstream PostGIS, pinned to the 3.6 series: a source build takes the
        # newest 3.6.x tag, a package install asks for the 3.6 package.
        pgedge=False,
        version_series="3.6",
        build_style="autotools",
        # Neither family names it the pgedge- way. RHEL/PGDG: postgis36_17;
        # Debian/PGDG: postgresql-17-postgis-3 (the 3.x series package).
        package_templates=(
            ("rhel", "postgis{series_compact}_{major}"),
            ("deb", "postgresql-{major}-postgis-3"),
        ),
        # PostGIS's ./autogen.sh regenerates configure, so it needs the
        # autotools (libtool provides libtoolize); configure then needs GEOS,
        # PROJ and GDAL and parses XML, JSON and protobuf, found through
        # pkg-config. These sit on top of the C toolchain a source-built
        # cluster already has.
        build_deps=(
            ("rhel", ("libtool", "autoconf", "automake", "pkgconfig",
                      "geos-devel", "proj-devel", "gdal-devel",
                      "libxml2-devel", "json-c-devel", "protobuf-c-devel",
                      "protobuf-c-compiler")),
            ("deb", ("libtool", "autoconf", "automake", "pkg-config",
                     "libgeos-dev", "libproj-dev", "libgdal-dev",
                     "libxml2-dev", "libjson-c-dev", "libprotobuf-c-dev",
                     "protobuf-c-compiler")),
        ),
        min_pg_major=12,
        summary="spatial types, indexes and functions built on GEOS, PROJ "
                "and GDAL — pinned to the 3.6 series",
    ),
}

# What people type. The package is called pgedge-lolor; the extension is lolor.
ALIASES = {}
for _key in CATALOG:
    ALIASES[_key] = _key
    ALIASES[f"pgedge-{_key}"] = _key
    ALIASES[f"pgedge_{_key}"] = _key


def display_name(key):
    """How a selection is written back: pgedge-<name> for a pgEdge product, the
    bare name for an upstream one such as postgis."""
    spec = CATALOG[key]
    return key if not spec.pgedge else f"pgedge-{key}"


def known_names():
    return sorted(display_name(name) for name in CATALOG)


def canonical(name):
    """Resolve what the user typed to a catalogue key."""
    key = ALIASES.get(str(name).strip().lower())
    if not key:
        raise ValueError(
            f"unknown extension {name!r}. Available: "
            f"{', '.join(known_names())} (or 'none')"
        )
    return key


# ---------------------------------------------------------------------------
# The --pg-extensions value
# ---------------------------------------------------------------------------

ENTRY = re.compile(
    r"^(?P<name>[A-Za-z0-9_-]+)"
    r"(?::(?P<mode>[A-Za-z]+))?"
    r"(?:@(?P<ref>[^\s,]+))?$"
)


def parse(value, default_mode=MODE_PACKAGES):
    """Turn a --pg-extensions value into a list of selections.

    Each entry is `name[:mode[@ref]]`:

        pgedge-lolor
        pgedge-lolor:source@v1.2.0,pgedge-snowflake:packages

    The mode defaults to how the cluster itself is being deployed, which is
    almost always what someone means: a source-built cluster has no pgEdge
    repository configured to install a package from.

    Returns [{"name", "mode", "ref"}, ...], ordered and de-duplicated; an empty
    list for "none".
    """
    text = str(value or "").strip()
    if text.lower() in NONE_VALUES:
        return []

    if default_mode not in VALID_MODES:
        raise ValueError(f"unknown mode {default_mode!r}")

    selections = []
    seen = set()
    for raw in re.split(r"[,\s]+", text):
        if not raw:
            continue
        match = ENTRY.match(raw)
        if not match:
            raise ValueError(
                f"cannot read {raw!r} as an extension. Use name, name:mode or "
                f"name:mode@ref — for example pgedge-lolor:source@v1.2.0"
            )
        key = canonical(match.group("name"))
        mode = (match.group("mode") or default_mode).lower()
        if mode == "package":
            mode = MODE_PACKAGES
        if mode not in VALID_MODES:
            raise ValueError(
                f"{raw}: mode must be {' or '.join(VALID_MODES)}, not {mode!r}"
            )
        ref = match.group("ref") or ""
        if mode == MODE_PACKAGES and ref:
            raise ValueError(
                f"{raw}: a ref only applies to a source build — a package "
                f"comes at whatever version the channel offers. Use "
                f"{match.group('name')}:source@{ref}"
            )
        if key in seen:
            raise ValueError(f"{match.group('name')} is listed twice")
        seen.add(key)
        spec = CATALOG[key]
        if mode == MODE_SOURCE:
            # A series-pinned extension (postgis) has no fixed default ref: the
            # newest in-series tag is resolved at build time, so leave it empty
            # unless one was given explicitly.
            default = "" if spec.version_series else spec.default_ref
        else:
            default = ""
        selections.append({"name": key, "mode": mode, "ref": ref or default})
    return selections


def unparse(selections):
    """The --pg-extensions string that would reproduce `selections`."""
    if not selections:
        return "none"
    parts = []
    for item in selections:
        text = f"{display_name(item['name'])}:{item['mode']}"
        if item["mode"] == MODE_SOURCE and item.get("ref"):
            text += f"@{item['ref']}"
        parts.append(text)
    return ",".join(parts)


def describe(selections):
    """One line per selection, for a plan preview or a report."""
    from aspects import repositories
    lines = []
    for item in selections:
        spec = CATALOG[item["name"]]
        if item["mode"] == MODE_SOURCE:
            repo = repositories.repo_for(spec.name)
            where = repo.rsplit('/', 1)[-1]
            if item.get("ref"):
                origin = f"built from {where}@{item['ref']}"
            elif spec.version_series:
                origin = f"built from {where}@latest {spec.version_series}.x tag"
            else:
                origin = f"built from {where}@{spec.default_ref}"
        elif spec.pgedge:
            origin = "from the pgEdge packages"
        else:
            origin = "from the OS / PGDG packages"
        lines.append(f"{spec.name}: {origin} — {spec.summary}")
    return lines


def validate(selections, pg_major, node_count=0):
    """Refuse combinations that cannot work, before anything is installed."""
    major = pg_server_management.major_of(str(pg_major))
    try:
        major_number = int(re.sub(r"\D.*$", "", str(major)) or 0)
    except ValueError:
        major_number = 0

    for item in selections:
        spec = CATALOG[item["name"]]
        if spec.min_pg_major and major_number and major_number < spec.min_pg_major:
            raise ValueError(
                f"{spec.name} needs PostgreSQL {spec.min_pg_major} or newer; "
                f"this cluster is on {pg_major}"
            )
        if spec.guc_max and node_count > spec.guc_max:
            raise ValueError(
                f"{spec.name} identifies a node with {spec.guc} in 1.."
                f"{spec.guc_max}, and this cluster has {node_count} nodes"
            )
    return True


# ---------------------------------------------------------------------------
# Per-node identity
# ---------------------------------------------------------------------------


def installed_on(executor, plan, node):
    """Which catalogue extensions this node actually has, by probe.

    The saved plan says what was asked for. This says what is there, and the
    two can differ: an extension created by hand, or a cluster whose state
    predates it being recorded. For a node about to join, the second question
    is the one that matters — what it has to be able to replay.
    """
    found = pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SELECT string_agg(extname, ',' ORDER BY extname) FROM pg_extension "
        "WHERE extname IN ("
        + ", ".join("'" + name + "'" for name in sorted(CATALOG))
        + ");",
        dbname=plan.db_name, node=node.name, default="",
    )
    return [name for name in (found or "").split(",") if name]


#: Extensions that must already exist on a node before zodan will let it join,
#: when the source replicates their tables. zodan checks this itself and
#: refuses with "Please run CREATE EXTENSION <name> on the new node first".
JOIN_REQUIRES = ("lolor",)


def replicated_tables_in(executor, plan, node, schema):
    """How many of this schema's tables the node has in a replication set.

    The same question zodan's prerequisite asks of the source before it will
    let a node join: if the answer is non-zero, the joining node needs the
    extension that owns them.
    """
    value = pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT count(*) FROM spock.tables WHERE nspname = "
        f"'{schema}' AND set_name IS NOT NULL;",
        dbname=plan.db_name, node=node.name, default="0",
    )
    try:
        return int((value or "0").strip() or 0)
    except ValueError:
        return 0


#: The Spock version at which zodan started requiring lolor to be created on a
#: joiner *before* the join, rather than refusing a joiner that already carries
#: it. (major, minor) tuple; see required_before_join.
_LOLOR_BEFORE_JOIN_FROM = (5, 1)


def _version_pair(text):
    """(major, minor) from a version string like '5.1.0', or None."""
    match = re.match(r"\s*(\d+)\.(\d+)", str(text or ""))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def _before_join_requires_lolor(joiner_executor, plan, joiner):
    """Whether the joining node's zodan wants lolor created before it joins.

    Decided from the *joining* node's live Spock version, not the source's:
    `spock.add_node` runs on the new node, so it is the new node's copy of
    zodan's `verify_node_prerequisites` that enforces the rule. In a
    mixed-version add (source 5.0.15, joiner 5.1.0) the two disagree, and the
    joiner wins. Falls back to the spock_major label only when the joiner's
    live version cannot be read (before the join it always can -- spock is
    created on the joiner first).
    """
    from aspects import spock_management
    try:
        live = spock_management.spock_version(joiner_executor, plan, joiner)
    except Exception:
        live = None
    pair = _version_pair(live)
    if pair is not None:
        return pair >= _LOLOR_BEFORE_JOIN_FROM
    # Live version unreadable: fall back to the coarse label. 60+ means main,
    # which wants lolor before; a 50 label we cannot refine defaults to the
    # historical 5.0.x behaviour (nothing before the join).
    try:
        major = int(str(plan.spock_major))
    except (TypeError, ValueError):
        major = 0
    return major >= 60


def required_before_join(source_executor, plan, source,
                         joiner_executor=None, joiner=None, selections=None):
    """Selections that have to be created on a joiner before it can join.

    Two nodes decide this, and they can run different Spock minors:

    * **Which direction** -- read from the *joining* node (`joiner`), because
      `spock.add_node` runs on the new node and it is the new node's copy of
      zodan's `verify_node_prerequisites` that enforces the rule. zodan's check
      reversed between Spock minors (not the coarse spock_major label): Spock
      5.0.x's zodan *refuses* a joiner whose database already carries lolor
      ("Database ... has the lolor extension installed or remaining lolor
      data"), so there lolor is created only *after* the cross-wire, exactly as
      a fresh deployment does (see deploy_cluster.py and CLAUDE.md). Spock
      5.1.0 reversed it: its structure synchronization can no longer create
      lolor, so zodan now *requires* CREATE EXTENSION lolor on the new node
      *before* the join ("This version of lolor cannot be created by the
      structure synchronization. Please run CREATE EXTENSION lolor on the new
      node first."). spock60/main wants it that way too.

    * **Whether lolor is relevant at all** -- read from the *source*, because
      what matters is whether the source is replicating lolor's tables, which
      is what zodan looks at on the other side.

    So a mixed-version add of a 5.1.0 joiner onto a 5.0.15 source still creates
    lolor before the join (the joiner's zodan demands it), even though the
    source alone would have said "after". `joiner`/`joiner_executor` default to
    the source for a uniform cluster, where the two versions are the same.
    """
    if joiner is None:
        joiner, joiner_executor = source, source_executor
    if not _before_join_requires_lolor(joiner_executor, plan, joiner):
        return []
    selections = selections if selections is not None else selections_of(plan)
    known = {item["name"]: item for item in selections}
    needed = []
    for name in JOIN_REQUIRES:
        spec = CATALOG.get(name)
        if spec is None or not is_created(source_executor, plan, source, spec):
            continue
        # Replicating its tables makes it mandatory; merely having it installed
        # makes it worth matching, and zodan allows that as long as the
        # joiner's own tables are empty -- which a node that has just
        # bootstrapped satisfies.
        needed.append(known.get(name) or selection_for(name))
    return needed


def selection_for(name, mode=MODE_PACKAGES, ref=""):
    """A selection entry for one extension, for a cluster that has it already."""
    key = canonical(name)
    return {"name": key, "mode": mode, "ref": ref}


def preload_libraries(selections):
    """Libraries that must be in shared_preload_libraries for these to work.

    Returned in a stable order so the rendered parameter does not churn between
    runs and show up as a configuration change that is not one.
    """
    return sorted(CATALOG[item["name"]].library
                  for item in selections or []
                  if CATALOG[item["name"]].preload)


def node_id(plan, node):
    """The value for this node's identity GUCs.

    Taken from the number in the node's name — n3 is 3 — because that is the
    only thing about a node that never moves. Position in the cluster does:
    remove n2 from n1,n2,n3 and n3 slides from third to second, so the next
    node added would be handed 3, which n3 is already generating ids under.
    Two nodes sharing a value is precisely what these GUCs exist to prevent,
    and nothing would detect it until the ids collided.

    Names without a number, or a cluster where two names yield the same one,
    fall back to position — still unique within a single deployment, which is
    where that case arises.

    A standby takes its leader's number: it is a byte-for-byte copy, and when
    Patroni promotes it, it must keep issuing ids as the node it replaced.
    """
    target = node
    if not node.is_spock and node.leader:
        try:
            target = plan.node(node.leader)
        except KeyError:
            target = node

    members = list(plan.spock_nodes)
    if all(n.name != target.name for n in members):
        members = members + [target]

    numbers = {n.name: _number_in(n.name) for n in members}
    usable = [value for value in numbers.values() if value]
    # lolor's range is 1-15, so a cluster of n14, n15, n20 cannot take its ids
    # from the names however convenient that would be. Position is always
    # within range, because validate() refuses a cluster larger than the range.
    ceiling = min((CATALOG[key].guc_max for key in CATALOG
                   if CATALOG[key].guc_max), default=0)
    in_range = not ceiling or all(value <= ceiling for value in usable)
    if (len(usable) == len(members) and len(set(usable)) == len(members)
            and in_range):
        return numbers[target.name]

    for index, member in enumerate(members, start=1):
        if member.name == target.name:
            return index
    return 1


def _number_in(name):
    """The trailing number in a node name, or 0 when it has none."""
    match = re.search(r"(\d+)\s*$", str(name))
    if not match:
        return 0
    return int(match.group(1))


# ---------------------------------------------------------------------------
# Installing
# ---------------------------------------------------------------------------


def selections_of(plan):
    """The extensions this cluster asked for, from saved state or a plan."""
    return list(getattr(plan, "pg_extensions", None) or [])


def packages_for(selections, family, pg_major):
    return [CATALOG[item["name"]].package(family, pg_major)
            for item in selections if item["mode"] == MODE_PACKAGES]


def install_packages(executor, family, selections, pg_major, node=None,
                     run_logger=None):
    """Install the packaged extensions on one host. Returns the names."""
    packages = packages_for(selections, family, pg_major)
    if not packages:
        return []
    names, _ = package_management.install(executor, family, packages, node=node)
    if run_logger:
        run_logger.info(f"    {node}: installed {', '.join(packages)}")
    return names


def checkout(executor, spec, ref, node=None):
    """Clone one extension at a branch or tag. Returns (dir, revision)."""
    from aspects import repositories
    repo = repositories.repo_for(spec.name)
    target = f"{BUILD_ROOT}/{spec.name}"
    executor.run(f"mkdir -p {BUILD_ROOT}", node=node)
    # rm and clone as one command: a transport drop retries the whole thing,
    # and git clone refuses a target directory that a partial clone left
    # behind, so the retry must clear it first.
    executor.run_detached(
        f"rm -rf {shlex.quote(target)} && "
        f"git clone --branch {shlex.quote(ref)} --depth 1 "
        f"{shlex.quote(repo)} {shlex.quote(target)}",
        node=node, message=f"clone {spec.name}@{ref}", timeout=900,
    )
    _, revision = executor.try_run(
        f"git -C {shlex.quote(target)} rev-parse --short HEAD", node=node
    )
    return target, revision.strip()


def build(executor, spec, ref, bin_dir, node=None, jobs=None, arch=""):
    """Build and install one selection from source. Returns a details dict.

    Which build this is depends on what the thing is, and the two have nothing
    in common beyond the clone: an extension is compiled against a particular
    PostgreSQL with PGXS and installed into its prefix, while a tool is
    compiled with the Go toolchain and installed as a binary on the host.
    """
    source_dir, revision = checkout(executor, spec, ref, node=node)
    details = {"extension": spec.name, "kind": spec.kind, "ref": ref,
               "revision": revision, "source_dir": source_dir}
    if spec.is_tool:
        details.update(_build_tool(executor, spec, source_dir, node=node,
                                   arch=arch))
    elif spec.build_style == "autotools":
        details.update(_build_autotools(executor, spec, source_dir, bin_dir,
                                        node=node, jobs=jobs))
    else:
        details.update(_build_pgxs(executor, spec, source_dir, bin_dir,
                                   node=node, jobs=jobs))
    return details


def _build_pgxs(executor, spec, source_dir, bin_dir, node=None, jobs=None):
    """What both extension repositories document: pg_config on PATH, then
    `make USE_PGXS=1` and `make USE_PGXS=1 install`."""
    jobs_flag = f"-j{jobs}" if jobs else "-j$(nproc)"
    env = f"PATH={shlex.quote(bin_dir)}:$PATH USE_PGXS=1"

    executor.try_run(f"cd {shlex.quote(source_dir)} && {env} make clean",
                     node=node)
    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} make {jobs_flag}",
        node=node, message=f"make {spec.name}", timeout=1800,
    )
    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} make install",
        node=node, message=f"make install {spec.name}", timeout=900,
    )

    # A PGXS install that produced no control file installed nothing CREATE
    # EXTENSION can find, and the failure would otherwise surface much later.
    ok, share_dir = executor.try_run(
        f"{shlex.quote(bin_dir)}/pg_config --sharedir", node=node
    )
    control = f"{share_dir.strip()}/extension/{spec.name}.control"
    found, _ = executor.try_run(f"test -f {shlex.quote(control)}", node=node)
    if ok and not found:
        raise RuntimeError(
            f"{spec.name} built but {control} is missing after make install — "
            f"nothing for CREATE EXTENSION {spec.name} to load"
        )
    return {"control": control}


def _build_autotools(executor, spec, source_dir, bin_dir, node=None, jobs=None):
    """What PostGIS documents: generate configure, point it at this cluster's
    pg_config, then make and make install.

    Heavier than PGXS and with real external dependencies (GEOS, PROJ, GDAL),
    which build_on_host installs before this runs. The control-file check is the
    same as the PGXS path: a build that installs no <name>.control has produced
    nothing CREATE EXTENSION can find.
    """
    jobs_flag = f"-j{jobs}" if jobs else "-j$(nproc)"
    env = f"PATH={shlex.quote(bin_dir)}:$PATH"

    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} ./autogen.sh",
        node=node, message=f"autogen {spec.name}", timeout=600,
    )
    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} ./configure "
        f"--with-pgconfig={shlex.quote(bin_dir)}/pg_config",
        node=node, message=f"configure {spec.name}", timeout=1800,
    )
    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} make {jobs_flag}",
        node=node, message=f"make {spec.name}", timeout=3600,
    )
    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && {env} make install",
        node=node, message=f"make install {spec.name}", timeout=1200,
    )

    ok, share_dir = executor.try_run(
        f"{shlex.quote(bin_dir)}/pg_config --sharedir", node=node
    )
    control = f"{share_dir.strip()}/extension/{spec.name}.control"
    found, _ = executor.try_run(f"test -f {shlex.quote(control)}", node=node)
    if ok and not found:
        raise RuntimeError(
            f"{spec.name} built but {control} is missing after make install — "
            f"nothing for CREATE EXTENSION {spec.name} to load"
        )
    return {"control": control}


def _in_series(version, series):
    """Is `version` within the `series` minor line? '3.6.1' is in '3.6'; '3.60.0'
    and '3.5.0' are not."""
    version = str(version or "")
    series = str(series or "")
    return version == series or version.startswith(series + ".")


def latest_series_tag(executor, repo, series, node=None):
    """The newest stable release tag within `series` on a git remote, or ''.

    Pre-releases (alpha/beta/rc) are skipped so a cluster never silently builds
    an 3.6.0rc1 when 3.6.0 exists. Tags outside the series are ignored.
    """
    from aspects import component_updates as cu

    ok, output = executor.try_run(
        f"git ls-remote --tags --refs {shlex.quote(repo)} 2>/dev/null",
        node=node, timeout=120,
    )
    if not ok:
        return ""
    best_tag, best_version = "", ""
    for raw in output.splitlines():
        match = re.search(r"refs/tags/(\S+)", raw)
        if not match:
            continue
        tag = match.group(1)
        version = cu._version_from(tag)
        if not version or not _in_series(version, series):
            continue
        if re.search(r"(alpha|beta|rc)", tag, re.IGNORECASE):
            continue
        if not best_version or cu.is_newer(version, best_version):
            best_tag, best_version = tag, version
    return best_tag


def resolve_source_ref(executor, spec, ref, node=None):
    """The git ref a source build should check out.

    For an unpinned extension this is just the ref the plan carries (or the
    spec's default branch). For a series-pinned one (postgis), an explicit ref
    must be inside the series, and an absent one resolves to the newest
    in-series tag upstream.
    """
    if not spec.version_series:
        return ref or spec.default_ref

    from aspects import component_updates as cu, repositories

    if ref:
        version = cu._version_from(ref)
        if version and not _in_series(version, spec.version_series):
            raise ValueError(
                f"{spec.name} is pinned to the {spec.version_series}.x series; "
                f"{ref!r} is outside it"
            )
        return ref

    tag = latest_series_tag(
        executor, repositories.repo_for(spec.name), spec.version_series,
        node=node,
    )
    if not tag:
        raise RuntimeError(
            f"no {spec.version_series}.x release tag found upstream for "
            f"{spec.name} — cannot choose a version to build"
        )
    return tag


def go_requirement(executor, source_dir, node=None):
    """The Go version this checkout's go.mod insists on, or "".

    Read rather than assumed. A constant in this file is a guess about someone
    else's repository and drifts the moment they raise theirs: ACE moved to
    1.26.10 while the guess here said 1.26.0, so a host with 1.26.7 passed our
    check and then failed Go's.
    """
    ok, output = executor.try_run(
        f"grep -m1 -E '^go [0-9]' {shlex.quote(source_dir)}/go.mod "
        f"2>/dev/null", node=node,
    )
    if not ok:
        return ""
    match = re.search(r"^go\s+(\d+(?:\.\d+)*)", (output or "").strip())
    return match.group(1) if match else ""


def _build_tool(executor, spec, source_dir, node=None, arch=""):
    """What ACE's README documents: install Go, then `go build -o ace ./cmd/ace/`
    and put the binary on PATH."""
    required = go_requirement(executor, source_dir, node=node)
    go_version = ensure_go(executor, node=node, arch=arch, minimum=required)
    binary = spec.binary or spec.name
    installed = f"{TOOL_BIN_DIR}/{binary}"

    executor.run_detached(
        f"cd {shlex.quote(source_dir)} && "
        # GOTOOLCHAIN=auto lets Go fetch the exact toolchain go.mod asks for,
        # which is how it is meant to work. Red Hat's packages default it to
        # `local`, which turns a version it could have downloaded into
        # "go.mod requires go >= X (running Y; GOTOOLCHAIN=local)". The Go
        # installed above is the fallback for a host that cannot reach the
        # proxy.
        f"PATH={GO_ROOT}/bin:$PATH HOME=/root GOTOOLCHAIN=auto "
        f"{spec.build_command}",
        node=node, message=f"go build {spec.name}", timeout=1800,
    )
    executor.run(
        f"install -m 0755 {shlex.quote(source_dir)}/{binary} "
        f"{shlex.quote(installed)}",
        node=node, message=f"install {binary}",
    )
    ran, version = executor.try_run(
        f"{shlex.quote(installed)} --version 2>&1 | head -1", node=node
    )
    if not ran:
        raise RuntimeError(
            f"{spec.name} built but {installed} does not run — the binary is "
            f"there and unusable, which nothing later would report"
        )
    return {"binary": installed, "go_version": go_version,
            "tool_version": version.strip()}


def ensure_go(executor, node=None, arch="", version=None, minimum=None):
    """Install the Go toolchain if the host has none new enough.

    `minimum` is what the thing being built actually requires — read from its
    go.mod — and the version installed when the host falls short. A
    distribution's Go counts: Rocky 9 ships one, and the question is only
    whether it is new enough, not where it came from.

    GO_VERSION is the floor used when go.mod cannot be read, not a target.
    """
    minimum = str(minimum or "") or GO_VERSION
    # Install exactly what is required, unless our own floor is higher.
    version = str(version or "") or (
        minimum if _go_number(minimum) >= _go_number(GO_VERSION) else GO_VERSION
    )
    wanted = _go_number(minimum)

    for probe in ("go version 2>/dev/null",
                  f"{GO_ROOT}/bin/go version 2>/dev/null"):
        _, current = executor.try_run(probe, node=node)
        match = re.search(r"go(\d+(?:\.\d+)*)", current or "")
        if match and _go_number(match.group(1)) >= wanted:
            return match.group(1)

    go_arch = "arm64" if str(arch) in ("aarch64", "arm64") else "amd64"
    url = GO_RELEASE_URL.format(version=version, arch=go_arch)
    tarball = f"/tmp/go{version}.linux-{go_arch}.tar.gz"
    executor.run(f"curl -fL -o {shlex.quote(tarball)} {shlex.quote(url)}",
                 node=node, message=f"download Go {version} ({go_arch})",
                 timeout=900)
    executor.run(
        f"rm -rf {GO_ROOT} && tar -C /usr/local -xzf {shlex.quote(tarball)} && "
        f"rm -f {shlex.quote(tarball)}",
        node=node, message=f"install Go {version}",
    )
    executor.write_file(
        "/etc/profile.d/pgedge-go.sh",
        f"# Managed by pg-cluster-deployment\nexport PATH={GO_ROOT}/bin:$PATH\n",
        owner="root", mode="644", node=node,
    )
    return version


def _go_number(version):
    """1.26.0 -> (1, 26, 0), for comparing without parsing twice."""
    parts = re.findall(r"\d+", str(version))[:3]
    return tuple(int(p) for p in parts) + (0,) * (3 - len(parts))


def _build_deps_for(spec, family):
    """The extra OS packages this extension's source build needs on `family`."""
    for fam, pkgs in spec.build_deps:
        if fam == family:
            return pkgs
    return ()


def build_on_host(executor, plan, host, selections, run_logger=None,
                  bin_dir=None, pg_major=None):
    """Build every source-mode extension on one host. Returns details.

    Extensions compile against a specific PostgreSQL prefix. `host.bin_dir` is
    the cluster's major, which is right for every node in a normal deploy — but
    a node added on a *different* major (a pg18 node joining a pg16 cluster)
    must have its extensions built against its own prefix, or its database has
    none of them and the joining structure sync's CREATE EXTENSION fails.
    `bin_dir`/`pg_major` override the host's for exactly that case.
    """
    from aspects import source_build

    target_bin = bin_dir or host.bin_dir
    target_major = pg_major or plan.pg_major

    wanted = [item for item in selections if item["mode"] == MODE_SOURCE]
    if not wanted:
        return {}

    # What the build needs depends on what is being built. An extension is
    # compiled against PostgreSQL, so it wants the C toolchain and that
    # server's headers — which a source-built cluster already has from building
    # PostgreSQL itself. A tool compiles against nothing of PostgreSQL's, so
    # putting flex, bison and libicu-devel on a packaged host to produce a Go
    # binary would be a lot of installing for no reason.
    needs_pg_headers = any(not CATALOG[item["name"]].is_tool for item in wanted)
    if needs_pg_headers and plan.deploy_mode != MODE_SOURCE:
        source_build.install_build_dependencies(executor, host.family,
                                                node=host.name)
        devel = platform_detect.devel_packages(host.family, target_major)
        package_management.install(executor, host.family, devel,
                                   node=host.name, allow_missing=True)
    elif not needs_pg_headers:
        # Only git and the means to fetch a tarball; Go brings its own.
        package_management.install(executor, host.family,
                                   ["git", "curl", "tar"], node=host.name,
                                   allow_missing=True)

    # Per-extension external dependencies (PostGIS needs GEOS/PROJ/GDAL), on top
    # of whatever the toolchain above provided. These are hard requirements, so
    # a missing one fails here, loudly, naming the package — rather than ~20
    # minutes later as an opaque "could not find GEOS" from ./configure. On
    # RHEL the geo -devel packages live in EPEL and CRB, so the hint points
    # there, which is the usual cause.
    for item in wanted:
        deps = _build_deps_for(CATALOG[item["name"]], host.family)
        if not deps:
            continue
        try:
            package_management.install(executor, host.family, list(deps),
                                       node=host.name, allow_missing=False)
        except RuntimeError as exc:
            hint = ""
            if host.family == "rhel":
                hint = (
                    "\nThese build dependencies come from EPEL and CRB. Enable "
                    "them on the host and retry:\n"
                    "  dnf install -y epel-release\n"
                    "  dnf config-manager --set-enabled crb"
                )
            raise RuntimeError(
                f"{CATALOG[item['name']].name}: a source build dependency could "
                f"not be installed.{hint}\n\n{exc}"
            ) from exc

    details = {}
    jobs = (plan.source_build or {}).get("jobs")
    arch = (getattr(host, "platform", None) or {}).get("arch", "")
    for item in wanted:
        spec = CATALOG[item["name"]]
        ref = resolve_source_ref(executor, spec, item.get("ref") or "",
                                 node=host.name)
        if run_logger:
            run_logger.info(f"    {host.name}: building {spec.name}@{ref}")
        details[spec.name] = build(executor, spec, ref, target_bin,
                                   node=host.name, jobs=jobs, arch=arch)
        if run_logger:
            run_logger.info(
                f"    {host.name}: {spec.name} {details[spec.name]['revision']} "
                f"installed"
            )
    return details


# ---------------------------------------------------------------------------
# Creating, in the database
# ---------------------------------------------------------------------------


def preloaded_libraries(executor, plan, node):
    value = pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SHOW shared_preload_libraries;", dbname=plan.db_name,
        node=node.name, default="",
    )
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _is_preloaded(executor, plan, node, spec):
    return spec.library in preloaded_libraries(executor, plan, node)


def _preload_target(executor, plan, node, spec):
    """What shared_preload_libraries should say, keeping what is already there."""
    libraries = preloaded_libraries(executor, plan, node)
    if spec.library not in libraries:
        libraries.append(spec.library)
    return ",".join(libraries)


def is_created(executor, plan, node, spec):
    """Is this extension already registered in the node's database?"""
    found = pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT 1 FROM pg_extension WHERE extname = '{spec.name}';",
        dbname=plan.db_name, node=node.name, default="",
    )
    return bool((found or "").strip())


def create_on_node(executor, plan, node, selections=None, run_logger=None,
                   strict=True):
    """Create each extension and give this node its identity. Returns names.

    The order is forced by how PostgreSQL handles a GUC that an extension
    defines. `lolor.node` does not exist until lolor's shared library has run
    its _PG_init, and ALTER SYSTEM validates against the GUCs the *current
    session* knows — so setting it first fails with "unrecognized configuration
    parameter", and creating the extension is not enough either, because
    CREATE EXTENSION does not load the library into the session.

    So the extension is created first, and set_node_identity then stores the
    value: in the scope's DCS configuration under Patroni, or with LOAD and
    ALTER SYSTEM in one session without it. Either way it ends up in a
    configuration file, which every later backend reads as a custom
    placeholder whether or not the library is loaded.

    `strict` is False for a node joining an existing cluster. There, zodan's
    structure sync may already have copied the extension's own tables across
    before this runs, and CREATE EXTENSION would collide with them — the node
    still needs its identity GUC, which is the part that cannot be recovered
    by hand later without knowing what every other node holds.
    """
    selections = selections if selections is not None else selections_of(plan)
    if not selections:
        return []

    identity = node_id(plan, node)
    created = []
    for item in selections:
        spec = CATALOG[item["name"]]
        if spec.is_tool:
            # A tool runs beside the cluster, not inside it. There is nothing
            # to create in a database and no node identity to give it.
            continue

        if spec.preload and not _is_preloaded(executor, plan, node, spec):
            raise RuntimeError(
                f"{node.name}: {spec.name} is not in shared_preload_libraries, "
                f"and it refuses to be loaded on demand. A cluster deployed "
                f"with --pg-extensions gets this from its bootstrap block; one "
                f"that did not needs the setting added and the node restarted:"
                f"\n  patronictl -c {node.config_file} edit-config "
                f"{node.scope} --force -s "
                f"postgresql.parameters.shared_preload_libraries="
                f"{_preload_target(executor, plan, node, spec)}"
                f"\n  patronictl -c {node.config_file} restart {node.scope} "
                f"{node.name} --force"
            )

        if not is_created(executor, plan, node, spec):
            # Every node creates its own extension, so this CREATE EXTENSION
            # must stay local: shipped to a peer as replicated DDL it runs in
            # an apply background worker, where lolor refuses with "cannot
            # create the lolor extension from a background worker" and leaves a
            # benign but confusing row in spock.exception_log. The extension's
            # own tables are put in a replication set explicitly afterwards
            # (replicate_tables), so suppressing DDL replication here costs
            # nothing. (include_ddl_repset is left as-is.)
            #
            # Then any session GUC the extension needs set before it is
            # created, in the same -c so it is the same session: lolor refuses
            # CREATE EXTENSION while other sessions are connected unless
            # lolor.allow_other_sessions is on, and on a Patroni cluster the
            # leader always has Patroni's own connections open.
            prelude = "SET spock.enable_ddl_replication = off; " + "".join(
                f"SET {guc} = {value}; "
                for guc, value in spec.create_session_gucs
            )
            statement = f"{prelude}CREATE EXTENSION IF NOT EXISTS {spec.name};"
            if strict:
                pg_server_management.psql(
                    executor, node.bin_dir, node.pg_port, plan.db_user,
                    statement, dbname=plan.db_name, node=node.name,
                )
            else:
                code, output = pg_server_management.psql(
                    executor, node.bin_dir, node.pg_port, plan.db_user,
                    statement, dbname=plan.db_name, node=node.name, check=False,
                )
                if code != 0:
                    if run_logger:
                        run_logger.warn(
                            f"{node.name}: could not create {spec.name} "
                            f"({output.strip()[-200:]}). Its tables may have "
                            f"arrived through replication already; the node "
                            f"identity is still being set."
                        )
        elif run_logger:
            run_logger.node(node.name,
                            f"{spec.name} is already present — leaving it")

        if spec.guc:
            set_node_identity(executor, plan, node, spec, identity,
                              run_logger=run_logger)

        created.append(spec.name)
        if run_logger:
            run_logger.node(
                node.name,
                f"{spec.name} created"
                + (f", {spec.guc} = {identity}" if spec.guc else "")
            )
    return created


# Patroni applies a DCS change on its next HA loop (loop_wait, 10s by default),
# so allow a few of them before calling the change lost.
IDENTITY_TIMEOUT = 45
IDENTITY_INTERVAL = 2


def set_node_identity(executor, plan, node, spec, identity, run_logger=None):
    """Give this node its identity GUC, where it will survive a failover.

    Under Patroni it is written to the scope's DCS configuration, so the
    standbys carry it too. ALTER SYSTEM writes postgresql.auto.conf, which is
    not replicated: a standby built before the extension was created would have
    no id, and once promoted every snowflake.nextval() on it would fail.

    Without Patroni there are no standbys and no DCS, so it is ALTER SYSTEM.
    """
    if plan.uses_patroni:
        return _set_identity_through_patroni(executor, plan, node, spec,
                                             identity, run_logger=run_logger)
    return _set_identity_with_alter_system(executor, plan, node, spec,
                                           identity, run_logger=run_logger)


def _set_identity_through_patroni(executor, plan, node, spec, identity,
                                  run_logger=None):
    """Write the GUC to the DCS, then wait until the server reports it.

    The wait matters: callers go on to compare identities across the cluster
    or to join the node, and an id still in flight reads as no id at all.
    """
    # db_operations imports patroni_management, which imports this module.
    from aspects import db_operations

    ok, detail, _ = db_operations.guc_set(executor, plan, node, spec.guc,
                                          identity)
    if not ok:
        raise RuntimeError(
            f"{node.name}: could not set {spec.guc} = {identity}: {detail}")
    if run_logger:
        run_logger.node(node.name, detail)

    deadline = time.monotonic() + IDENTITY_TIMEOUT
    while True:
        reported = (pg_server_management.scalar(
            executor, node.bin_dir, node.pg_port, plan.db_user,
            f"SHOW {spec.guc};", dbname=plan.db_name, node=node.name,
            default="",
        ) or "").strip()
        if reported == str(identity):
            return True
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{node.name}: {spec.guc} = {identity} is in the DCS for "
                f"{node.scope}, but the server still reports "
                f"'{reported or 'nothing'}' after {IDENTITY_TIMEOUT}s. Check "
                f"that Patroni is running, and that no older value in "
                f"{node.data_dir}/postgresql.auto.conf overrides it."
            )
        time.sleep(IDENTITY_INTERVAL)


def _set_identity_with_alter_system(executor, plan, node, spec, identity,
                                    run_logger=None):
    """LOAD the library, then ALTER SYSTEM its node GUC, in one session.

    Falls back to ALTER SYSTEM alone when the LOAD is refused — a packaged
    build may name its library something other than the extension, and the GUC
    is recognised anyway if the library happens to be preloaded.
    """
    statements = [
        f"LOAD '{spec.library}';",
        f"ALTER SYSTEM SET {spec.guc} = {identity};",
        "SELECT pg_reload_conf();",
    ]
    code, output = pg_server_management.psql_session(
        executor, node.bin_dir, node.pg_port, plan.db_user, statements,
        dbname=plan.db_name, node=node.name, check=False,
    )
    if code == 0:
        return True

    if run_logger:
        run_logger.warn(
            f"{node.name}: could not set {spec.guc} after LOAD "
            f"'{spec.library}' ({output.strip()[-200:]}); trying without it"
        )
    pg_server_management.psql(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"ALTER SYSTEM SET {spec.guc} = {identity};",
        dbname=plan.db_name, node=node.name,
    )
    pg_server_management.psql(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SELECT pg_reload_conf();", dbname=plan.db_name, node=node.name,
    )
    return True


# Tables lolor creates and Spock must carry, or large objects replicate
# nowhere — which is the entire reason lolor exists. The third holds the
# comments of objects migrated from native storage: without it an unlink
# leaves the comment behind on the peers. Both READMEs say to add
# them to a replication set by hand; the deployment does it once, after
# cross-wiring, because a repset only exists from then on.
REPLICATED_TABLES = {
    "lolor": ("lolor.pg_largeobject", "lolor.pg_largeobject_metadata",
              "lolor.pg_largeobject_description"),
}

# Tables an older release of the extension does not have. Their absence is
# not a problem to report.
ABSENT_IN_OLDER_RELEASES = {
    "lolor.pg_largeobject_description",     # new in lolor 2.0.0
}


def replicate_tables(executor, plan, node, selections=None, repset="default",
                     run_logger=None):
    """Add each extension's own tables to a Spock replication set.

    Idempotent: spock.repset_add_table on a table already in the set reports
    that and changes nothing, so a re-run or a later node costs nothing.
    Returns (added, problems).
    """
    from aspects import spock_operations

    selections = selections if selections is not None else selections_of(plan)
    added, problems = [], []
    for item in selections:
        for table in REPLICATED_TABLES.get(item["name"], ()):
            if table in ABSENT_IN_OLDER_RELEASES:
                exists = pg_server_management.scalar(
                    executor, node.bin_dir, node.pg_port, plan.db_user,
                    f"SELECT to_regclass('{table}') IS NOT NULL;",
                    dbname=plan.db_name, node=node.name, default="",
                )
                if exists == "f":
                    continue
            ok, output = spock_operations.repset_add_table(
                executor, plan, node, repset, table, sync_data=False
            )
            if ok:
                added.append(table)
            elif "already" in output.lower():
                added.append(table)
            else:
                problems.append(f"{node.name}: {table}: {output.strip()[:160]}")
    if run_logger and added:
        run_logger.node(node.name,
                        f"{', '.join(added)} added to repset {repset}")
    return added, problems


def installed_versions(executor, plan, node, selections=None):
    """What is actually installed on a node, as {extension: version}."""
    selections = selections if selections is not None else selections_of(plan)
    found = {}
    for item in selections:
        spec = CATALOG[item["name"]]
        if spec.is_tool:
            continue
        version = pg_server_management.scalar(
            executor, node.bin_dir, node.pg_port, plan.db_user,
            f"SELECT extversion FROM pg_extension WHERE extname = "
            f"'{spec.name}';",
            dbname=plan.db_name, node=node.name, default="",
        )
        found[spec.name] = (version or "").strip()
    return found


def tool_versions(executor, selections=None, plan=None, node=None):
    """What the installed tools report, as {name: version line}.

    Separate from installed_versions because a tool leaves no row in
    pg_extension — the only evidence it is there is the binary answering.
    """
    selections = (selections if selections is not None
                  else selections_of(plan) if plan is not None else [])
    found = {}
    for item in selections:
        spec = CATALOG[item["name"]]
        if not spec.is_tool:
            continue
        binary = spec.binary or spec.name
        ok, output = executor.try_run(
            f"command -v {shlex.quote(binary)} >/dev/null 2>&1 && "
            f"{shlex.quote(binary)} --version 2>&1 | head -1", node=node
        )
        found[spec.name] = output.strip() if ok else ""
    return found


def node_identities(executor, plan, node, selections=None):
    """The identity GUCs as the server reports them, for a health report."""
    selections = selections if selections is not None else selections_of(plan)
    values = {}
    for item in selections:
        spec = CATALOG[item["name"]]
        if spec.is_tool or not spec.guc:
            continue
        values[spec.guc] = (pg_server_management.scalar(
            executor, node.bin_dir, node.pg_port, plan.db_user,
            f"SHOW {spec.guc};", dbname=plan.db_name, node=node.name,
            default="",
        ) or "").strip()
    return values
