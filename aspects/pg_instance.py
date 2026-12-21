#!/usr/bin/env python3
"""A PostgreSQL node the tool runs itself, without Patroni.

The counterpart of patroni_management for a cluster deployed with `ha: none`
(`--no-patroni`). Patroni normally does four things for a node: initdb, write
postgresql.conf and pg_hba.conf from the plan, start the postmaster and keep it
up, and promote a standby. This module does the first three with initdb and
pg_ctl, and the fourth does not exist: there are no standbys, no DCS, no
automatic failover, and a node that dies stays down until `service start` is
run against it. Spock on top is the same either way.

Everything takes an executor first, like the rest of `aspects`, and the
settings a node starts with are the same ones Patroni would have put in the
DCS (`patroni_management.server_parameters`), so a Spock node behaves
identically whichever layer runs it.
"""

import shlex

from aspects import auth_setup, patroni_management, pg_server_management

#: Where the postmaster's own early output lands before logging_collector
#: takes over; also what `logs` falls back to.
STARTUP_LOG = "logfile"

#: Directories the postmaster opens a Unix socket (and its lock file) in. A
#: source build has no package to create /var/run/postgresql, and /var/run is
#: tmpfs that a reboot clears, so the tool must create these itself. /tmp is a
#: fallback, but PostgreSQL requires *every* listed directory to exist — it
#: FATALs on the first missing one rather than skipping to the next — so a
#: missing /var/run/postgresql stops the server even though /tmp is there.
SOCKET_DIRS = ("/var/run/postgresql", "/tmp")


def config_file(node):
    """postgresql.conf, which the server reads from its data directory."""
    return f"{node.data_dir.rstrip('/')}/postgresql.conf"


def hba_file(node):
    return f"{node.data_dir.rstrip('/')}/pg_hba.conf"


def log_directory(node):
    """Where logging_collector writes; the same place as under Patroni."""
    return patroni_management.log_directory_for(node)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def parameters(plan, node):
    """The GUCs this node starts with, appended to postgresql.conf.

    Spock's requirements, logging and preload libraries come from the shared
    helper; edge-sync's synchronous settings are added when the plan asks for
    them (the framework owns synchronous_standby_names there in any case);
    and the listen settings are what Patroni would have rendered.
    """
    settings = patroni_management.server_parameters(plan)
    settings.update(patroni_management.edge_sync_parameters(plan, node))
    settings.update({
        "port": node.pg_port,
        "listen_addresses": "*",
        "unix_socket_directories": ",".join(SOCKET_DIRS),
    })
    return settings


def hba_entries(plan):
    return auth_setup.pg_hba_entries(plan.nodes, plan.db_user,
                                     cidrs=plan.extra_hba_cidrs)


def write_hba(executor, plan, node):
    """Render pg_hba.conf from the plan, replacing what initdb wrote.

    Regenerated whenever the plan's node list changes (add-node, remove-node),
    the way Patroni rewrites it on a reload; the caller reloads afterwards.
    """
    content = ("# Managed by pg-cluster-deployment — regenerated when the "
               "cluster's nodes change\n" + "\n".join(hba_entries(plan)) + "\n")
    executor.write_file(hba_file(node), content, owner=plan.db_user, mode="600",
                        node=node.name)
    return hba_file(node)


def initialise(executor, plan, node, run_logger=None):
    """initdb this node and put its configuration in place. Returns the
    config file path.

    The data directory is created fresh: this is the no-Patroni equivalent of
    a scope bootstrap, run once per node at deploy or add-node time. The
    superuser password is set by initdb itself, so the very first TCP
    connection with the .pgpass that auth_setup wrote already works.
    """
    parent = node.data_dir.rstrip("/").rsplit("/", 1)[0] or "/"
    executor.run(f"mkdir -p {shlex.quote(parent)}", node=node.name)
    executor.run(f"chown {plan.db_user}:{plan.db_user} {shlex.quote(parent)}",
                 node=node.name)
    pg_server_management.init_cluster(
        executor, node.bin_dir, node.data_dir, plan.db_user,
        guc_parameters=parameters(plan, node), node=node.name,
        password=plan.db_password,
    )
    write_hba(executor, plan, node)
    auth_setup.write_patroni_pgpass(
        executor, node.pgpass_file, plan.db_user, plan.db_password,
        node=node.name,
    )
    if run_logger:
        run_logger.node(node.name, f"initialised {node.data_dir}; settings in "
                                   f"{config_file(node)}")
    return config_file(node)


# ---------------------------------------------------------------------------
# Lifecycle, through pg_ctl
# ---------------------------------------------------------------------------


def _pg_ctl(node):
    return f"{node.bin_dir}/pg_ctl -D {shlex.quote(node.data_dir)}"


def ensure_socket_dirs(executor, plan, node):
    """Create every unix_socket_directories entry, owned by the db user.

    Runs before each start, not only at init: /var/run is tmpfs that a reboot
    clears, and a source build has no package to recreate /var/run/postgresql,
    so without this the postmaster FATALs on the socket lock file after any
    reboot. Idempotent — mkdir -p and chown on a directory that already exists
    are no-ops. /tmp is skipped (it always exists and is world-writable).
    """
    for directory in SOCKET_DIRS:
        if directory == "/tmp":
            continue
        quoted = shlex.quote(directory)
        executor.run(f"mkdir -p {quoted}", node=node.name)
        executor.run(f"chown {plan.db_user}:{plan.db_user} {quoted}",
                     node=node.name)


def is_running(executor, plan, node):
    """Whether a postmaster is up on this data directory (pg_ctl status)."""
    ok, _ = executor.try_run(f"{_pg_ctl(node)} status", user=plan.db_user,
                             node=node.name)
    return ok


def port_conflict(executor, node):
    """Something other than this node already listening on its port, or ''."""
    ok, output = executor.try_run(
        f"(ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) "
        f"| grep -E '[:.]{node.pg_port}[[:space:]]' | head -n 1",
        node=node.name,
    )
    if ok and output.strip():
        return (f"port {node.pg_port} on {node.host} already has a listener; "
                f"PostgreSQL cannot bind it — stop whatever holds the port, "
                f"or deploy with a different --base-port")
    return ""


def start(executor, plan, node, run_logger=None):
    """Start the postmaster. Returns a message."""
    if is_running(executor, plan, node):
        return f"PostgreSQL already running on port {node.pg_port}"
    ensure_socket_dirs(executor, plan, node)
    pg_server_management.start_server(
        executor, node.bin_dir, node.data_dir, node.pg_port, plan.db_user,
        node=node.name,
    )
    if run_logger:
        run_logger.node(node.name, f"pg_ctl start on port {node.pg_port}")
    return f"PostgreSQL started on port {node.pg_port} (pg_ctl)"


def stop(executor, plan, node, mode="fast"):
    """Stop the postmaster. Returns (ok, output).

    Success means the server is down afterwards — whether this call stopped
    it, it was already stopped, or a flaky transport lost pg_ctl's own reply.
    pg_ctl exits non-zero on an already-stopped server and says nothing when
    the SSH channel drops mid-command, so trusting its exit code alone reports
    a stop that worked as a failure. The end state is the truth: if no
    postmaster is running on this data directory, the stop succeeded.
    """
    ok, output = pg_server_management.stop_server(
        executor, node.bin_dir, node.data_dir, plan.db_user, mode=mode,
        node=node.name,
    )
    if ok and output:
        return True, output
    if not is_running(executor, plan, node):
        return True, output or f"PostgreSQL is not running on {node.name}"
    return False, output or f"PostgreSQL on {node.name} did not stop"


def restart(executor, plan, node):
    """Restart the postmaster, recovering across a flaky transport. (ok, output).

    A restart is a stop then a start, and `pg_ctl ... restart` is a single
    command whose exit status the SSH channel may never deliver: a drop leaves
    pg_ctl's result unknown and the postmaster in one of three states —
    restarted, still up (the restart never landed), or stopped partway through
    with nothing to bring it back. As with `stop`, the end state is the truth,
    not the exit code. So when the attempt does not report success, we judge by
    whether the node is up and accepting connections, and if the restart died
    with the postmaster down we start it ourselves before giving up — a lost
    reply must not be reported as a failure that also took the node offline.
    """
    ensure_socket_dirs(executor, plan, node)
    ok, output = executor.try_run(
        f"{_pg_ctl(node)} -o '-p {node.pg_port}' "
        f"-l {shlex.quote(node.data_dir)}/{STARTUP_LOG} -m fast -w restart",
        user=plan.db_user, node=node.name, timeout=600,
    )
    if ok:
        return True, output.strip() or f"PostgreSQL restarted on {node.name}"

    # pg_ctl failed or the transport lost its reply. Confirm the real state.
    detail = (output or "").strip()
    if not is_running(executor, plan, node):
        # The restart stopped the old postmaster but never started the new one;
        # bring it back the way `start` would rather than leaving it down.
        pg_server_management.start_server(
            executor, node.bin_dir, node.data_dir, node.pg_port, plan.db_user,
            node=node.name,
        )
    ready, why = wait_for_primary(executor, plan, node)
    if ready:
        note = f" (pg_ctl's reply was lost: {detail})" if detail else ""
        return True, f"PostgreSQL is up on {node.name} after restart{note}"
    return False, (f"PostgreSQL on {node.name} did not come back after a "
                   f"restart: {why}" + (f" ({detail})" if detail else ""))


def reload(executor, plan, node):
    """Returns (ok, output)."""
    ok, output = executor.try_run(f"{_pg_ctl(node)} reload", user=plan.db_user,
                                  node=node.name)
    return ok, output.strip() or f"configuration reloaded on {node.name}"


def wait_for_primary(executor, plan, node, timeout=180):
    """Block until the node answers queries as a primary. Returns (ok, detail).

    Without standbys every node is its own primary; "in recovery" here would
    mean a data directory restored from somewhere else, which is worth
    refusing to build a cluster on.
    """
    ready, detail = pg_server_management.wait_for_ready(
        executor, node.bin_dir, node.pg_port, plan.db_user, timeout=timeout,
        node=node.name,
    )
    if not ready:
        return False, detail
    in_recovery = pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SELECT pg_is_in_recovery();", node=node.name,
    )
    if (in_recovery or "").strip().lower() in ("t", "true"):
        return False, f"{node.name} is in recovery, so it cannot take writes"
    return True, f"accepting connections on port {node.pg_port}"


def logs(executor, plan, node, lines=50):
    """Recent server log: the newest collector file, else the startup log."""
    directory = log_directory(node)
    _, output = executor.try_run(
        f"newest=$(ls -t {shlex.quote(directory)}/*.log 2>/dev/null | head -n 1); "
        f"[ -n \"$newest\" ] && tail -n {int(lines)} \"$newest\"",
        node=node.name,
    )
    if (output or "").strip():
        return output.strip()
    _, output = executor.try_run(
        f"tail -n {int(lines)} {shlex.quote(node.data_dir)}/{STARTUP_LOG} "
        f"2>/dev/null",
        node=node.name,
    )
    return (output or "").strip() or f"no log output yet for {node.name}"


def configured_preload(executor, plan, node):
    """shared_preload_libraries as the config files will load it at next start.

    postgresql.auto.conf (what ALTER SYSTEM writes) overrides postgresql.conf,
    so it is read first. Returns the list, or [] when neither names it.
    """
    import re
    for conf in (f"{node.data_dir.rstrip('/')}/postgresql.auto.conf",
                 config_file(node)):
        ok, out = executor.try_run(
            f"grep -E '^[[:space:]]*shared_preload_libraries' "
            f"{shlex.quote(conf)} 2>/dev/null | tail -1",
            node=node.name,
        )
        if ok and (out or "").strip():
            match = re.search(r"=\s*'?([^'\n]*)'?", out)
            if match:
                # A list GUC is written '"spock", "lolor"': each element may
                # carry its own double quotes, so strip those and the spaces.
                return [part.strip().strip('"').strip()
                        for part in match.group(1).split(",")
                        if part.strip().strip('"').strip()]
    return []


def apply_preload(executor, plan, node, libraries):
    """Extend this node's shared_preload_libraries with ALTER SYSTEM.

    There is no DCS without Patroni, so the setting is written to the node's
    own postgresql.auto.conf. Extended, never replaced: setting it to just the
    new library would unload spock and take replication with it. Returns
    (ok, value) where value is what the config will now load at next start.
    """
    from aspects import pg_extensions

    configured = configured_preload(executor, plan, node)
    if not configured:
        # Nothing in the files names it yet: build on what is loaded now so
        # spock is never dropped.
        configured = pg_extensions.preloaded_libraries(executor, plan, node)
    wanted = list(configured)
    for library in libraries:
        if library not in wanted:
            wanted.append(library)
    value = ",".join(wanted)
    if wanted == configured:
        return True, value
    # shared_preload_libraries is a list GUC. ALTER SYSTEM SET ... = 'a,b'
    # stores the whole comma string as ONE library ("could not access file
    # a,b"), so each library is passed as its own quoted element and Postgres
    # records a proper list.
    elements = ", ".join("'" + lib.replace("'", "''") + "'" for lib in wanted)
    code, output = pg_server_management.psql(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"ALTER SYSTEM SET shared_preload_libraries = {elements};",
        dbname=plan.db_name, node=node.name, check=False,
    )
    if code != 0:
        return False, output.strip()
    pg_server_management.psql(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SELECT pg_reload_conf();", dbname=plan.db_name, node=node.name,
        check=False,
    )
    return True, value


def remove_instance(executor, plan, node):
    """Stop the node and delete its data directory and pgpass."""
    stop(executor, plan, node)
    executor.try_run(f"rm -rf {shlex.quote(node.data_dir)}", node=node.name)
    executor.try_run(f"rm -f {shlex.quote(node.pgpass_file)}", node=node.name)
    return node.data_dir
