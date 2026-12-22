#!/usr/bin/env python3
"""Patroni configuration, startup and cluster inspection.

Each Spock node is its own Patroni scope, and its standbys join that scope.
That shape matters: a Spock node is a multi-master participant whose identity
other nodes subscribe to, so it must never fail over *into* another Spock
node's data — only into its own physical standby.

    scope demo-n1 : n1 (leader)  n1s1 (replica)
    scope demo-n2 : n2 (leader)  n2s1 (replica)
            n1 <--- spock multi-master ---> n2

Patroni bootstraps each leader itself rather than adopting a cluster created by
initdb: bootstrap is the path Patroni is designed for, and it puts the Spock
GUCs in the DCS where every future member of the scope inherits them.

One systemd unit is written per node (patroni-<node>) instead of using the
packaged single `patroni` unit, because a host may carry several nodes.
"""

import json
import re
import shlex

import yaml
from urllib.parse import urlsplit

try:
    import yaml
except ImportError as exc:  # pragma: no cover - dependency guard
    raise SystemExit(
        "PyYAML is required to render Patroni configuration.\n"
        "  pip install -r requirements.txt"
    ) from exc

from aspects import (auth_setup, data_root, etcd_management, failover_callback,
                     pg_extensions, pg_server_management, service_management)

CONFIG_DIR = "/etc/patroni"
NAMESPACE = "/service/"

# DCS timings. ttl must exceed loop_wait + retry_timeout or a healthy leader can
# lose its lease during a slow etcd round-trip and trigger a needless failover.
DEFAULT_TTL = 30
DEFAULT_LOOP_WAIT = 10
DEFAULT_RETRY_TIMEOUT = 10
MAX_LAG_ON_FAILOVER = 1048576  # 1 MB

# Patroni's replication modes, as it spells them.
SYNC_OFF, SYNC_ON, SYNC_QUORUM = "off", "on", "quorum"
SYNC_MODES = (SYNC_OFF, SYNC_ON, SYNC_QUORUM)


def normalise_sync_mode(value):
    """Accept the words people use and return what Patroni expects.

    Patroni takes off/on/quorum (and booleans). "async"/"sync" are what the
    prompts and flags offer, because that is what the choice is called.
    """
    text = str(value if value is not None else "").strip().lower()
    if text in ("", "off", "false", "no", "async", "asynchronous"):
        return SYNC_OFF
    if text in ("on", "true", "yes", "sync", "synchronous"):
        return SYNC_ON
    if text == "quorum":
        return SYNC_QUORUM
    raise ValueError(
        f"unknown replication mode {value!r}; use one of: async (off), "
        f"sync (on), quorum"
    )


# Server logging. Patroni renders postgresql.conf itself, so none of this can
# be written into the file: it belongs in the DCS parameters, where every
# member of the scope reads it.
#
# log_directory is relative, which PostgreSQL resolves against the data
# directory — so each node's log lands beside its own data rather than in a
# shared place where two nodes on one host would interleave.
#
# The %a filename with truncate_on_rotation and a one-day age is the classic
# seven-day rotation: postgresql-Mon.log through postgresql-Sun.log, each
# overwritten when its day comes round again. No cron, no logrotate, no growth.
LOG_DIRECTORY = "log"
LOG_PARAMETERS = {
    "logging_collector": "on",
    "log_destination": "stderr",
    "log_directory": LOG_DIRECTORY,
    "log_filename": "postgresql-%a.log",
    "log_file_mode": "0640",
    "log_truncate_on_rotation": "on",
    "log_rotation_age": "1d",
    "log_rotation_size": "0",
    # Who, from where, in what transaction — the prefix you want when reading
    # one of these a week later.
    "log_line_prefix": "%m [%p] %q%u@%d/%a ",
    # debug1, so that conflict resolutions (logged at spock.conflict_log_level,
    # debug2) and Spock's worker lifecycle are in the file when a replication
    # question comes up. Lower it with --logging --set log_min_messages=warning
    # on a cluster where the volume matters more than the detail.
    "log_min_messages": "debug1",
    "log_min_error_statement": "error",
    "log_checkpoints": "on",
    "log_lock_waits": "on",
    "log_temp_files": "0",
    "log_autovacuum_min_duration": "0",
    "log_timezone": "UTC",
}

#: Changing this one costs a restart; the rest take a reload.
NEEDS_RESTART = ("logging_collector",)


def logging_parameters(overrides=None):
    """The server logging settings every node gets."""
    parameters = dict(LOG_PARAMETERS)
    parameters.update(overrides or {})
    return parameters


def log_directory_for(node):
    """Where this node's log files end up on disk."""
    return f"{node.data_dir.rstrip('/')}/{LOG_DIRECTORY}"


def apply_logging(executor, plan, node, overrides=None, node_name=None):
    """Push the logging settings into a running cluster's DCS.

    bootstrap.dcs was read once, when the scope was created, so a cluster that
    is already up takes this through patronictl. Returns (ok, detail).
    """
    parameters = logging_parameters(overrides)
    binary = patronictl_binary(executor, node=node_name or node.name)
    arguments = " ".join(
        f"-s {shlex.quote(f'postgresql.parameters.{key}={value}')}"
        for key, value in sorted(parameters.items())
    )
    ok, output = executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} edit-config "
        f"{shlex.quote(node.scope)} --force {arguments} 2>&1",
        node=node_name or node.name,
    )
    return ok, output.strip()


# ---------------------------------------------------------------------------
# Hand edits to postgresql.conf
# ---------------------------------------------------------------------------

#: Settings Patroni writes into postgresql.conf of its own accord, from its
#: defaults or from the member's role, without their being in the DCS or the
#: local YAML. Anything in the file that is neither here nor in those two is
#: something a person added — and Patroni will drop it at the next start.
PATRONI_OWN_PARAMETERS = frozenset({
    "cluster_name", "listen_addresses", "port", "hot_standby",
    "max_connections", "max_wal_senders", "max_replication_slots",
    "max_prepared_transactions", "max_locks_per_transaction",
    "track_commit_timestamp", "wal_level", "wal_log_hints",
    "max_worker_processes", "wal_keep_segments", "wal_keep_size",
    "hba_file", "ident_file", "unix_socket_directories",
    "synchronous_standby_names", "synchronous_commit",
    "shared_preload_libraries", "config_file", "data_directory",
    # A replica's connection to its leader; never something to copy anywhere.
    "primary_conninfo", "primary_slot_name", "restore_command",
    "recovery_target_timeline", "recovery_target", "recovery_target_lsn",
    "recovery_target_name", "recovery_target_time", "recovery_target_xid",
    "recovery_target_action", "recovery_min_apply_delay",
})

_SETTING_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*?)\s*$")


def parse_conf_settings(text):
    """{name: value} from postgresql.conf text, quotes stripped, comments and
    include lines ignored. Later lines win, as they do for the server."""
    settings = {}
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
        if not line or line.lower().startswith("include"):
            continue
        match = _SETTING_LINE.match(line)
        if not match:
            continue
        name, value = match.group(1).lower(), match.group(2)
        if len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1].replace("''", "'")
        settings[name] = value
    return settings


def local_overrides(executor, plan, node, node_name=None):
    """Settings a person put into this node's postgresql.conf by hand.

    Patroni regenerates that file from the DCS and its own YAML at every
    start, restart and reload — the file's own header says so — and anything
    else in it is gone afterwards. This is what would be lost: every setting
    in the file that the DCS does not hold, the node's YAML does not hold,
    and Patroni does not write of its own accord.
    """
    conf = f"{node.data_dir.rstrip('/')}/postgresql.conf"
    ok, text = executor.try_run(f"cat {shlex.quote(conf)} 2>/dev/null",
                                node=node_name or node.name)
    if not ok or not text.strip():
        return {}
    in_file = parse_conf_settings(text)

    managed = set(PATRONI_OWN_PARAMETERS)
    managed |= {k.lower() for k in
                configured_parameters(executor, node, node_name=node_name)}
    # What this tool seeded the scope's DCS with, read from the leader's
    # rendered config: the same facts even when show-config cannot answer
    # (an older Patroni, a scope that has not published its config).
    try:
        leader = plan.node(node.leader) if node.leader else node
        rendered = build_config(plan, leader)
        seeded = (rendered.get("bootstrap", {}).get("dcs", {})
                  .get("postgresql", {}).get("parameters") or {})
        local = rendered.get("postgresql", {}).get("parameters") or {}
    except Exception:
        seeded, local = {}, {}
    managed |= {k.lower() for k in seeded}
    managed |= {k.lower() for k in local}

    return {name: value for name, value in in_file.items()
            if name not in managed}


def preserve_local_overrides(executor, plan, node, node_name=None,
                             run_logger=None):
    """Move a node's hand-edited settings into its scope's DCS, so a restart
    keeps them — and so its standbys get them too.

    Returns (ok, kept, message). `kept` is the settings that were moved;
    empty with ok=True means there was nothing to lose.
    """
    overrides = local_overrides(executor, plan, node, node_name=node_name)
    if not overrides:
        return True, {}, ""

    binary = patronictl_binary(executor, node=node_name or node.name)
    arguments = " ".join(
        f"-s {shlex.quote(f'postgresql.parameters.{key}={value}')}"
        for key, value in sorted(overrides.items())
    )
    ok, output = executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} edit-config "
        f"{shlex.quote(node.scope)} --force {arguments} 2>&1",
        node=node_name or node.name,
    )
    if not ok:
        return False, {}, (
            f"{len(overrides)} setting(s) in {node.name}'s postgresql.conf "
            f"would be lost and could not be moved into the DCS: "
            f"{output.strip()[:200]}")

    # Verify rather than trust: an accepted edit-config that changed nothing
    # would otherwise be reported as "kept".
    now = {k.lower() for k in
           configured_parameters(executor, node, node_name=node_name)}
    missing = sorted(name for name in overrides if now and name not in now)
    if missing:
        return False, {}, (f"edit-config was accepted but the DCS does not "
                           f"show {', '.join(missing)}")

    names = ", ".join(sorted(overrides))
    if run_logger:
        run_logger.node(node.name, f"kept hand-set settings by moving them "
                                   f"into the DCS for {node.scope}: {names}")
    return True, overrides, (
        f"kept {len(overrides)} setting(s) from postgresql.conf by moving "
        f"them into the DCS for scope {node.scope}: {names}")


def configured_parameters(executor, node, node_name=None):
    """The scope's parameters as the DCS holds them, not as the server runs them.

    `SHOW` answers what this backend has loaded, which for anything needing a
    restart is the *old* value. Telling "configured, waiting for a restart"
    from "never configured" needs the DCS, and that is what show-config reads.
    """
    binary = patronictl_binary(executor, node=node_name or node.name)
    ok, output = executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} show-config "
        f"{shlex.quote(node.scope)} 2>/dev/null",
        node=node_name or node.name,
    )
    if not ok or not output.strip():
        return {}
    try:
        parsed = yaml.safe_load(output) or {}
    except Exception:
        return {}
    postgresql = parsed.get("postgresql") or {}
    return postgresql.get("parameters") or {}


def configured_preload(executor, node, node_name=None):
    """shared_preload_libraries as the DCS holds it, as a list."""
    value = configured_parameters(executor, node, node_name=node_name).get(
        "shared_preload_libraries", "")
    return [part.strip() for part in str(value).split(",") if part.strip()]


def apply_preload(executor, plan, node, libraries, node_name=None):
    """Extend a scope's shared_preload_libraries in the DCS.

    Extended, never replaced: setting it to just the new library would unload
    spock and take the cluster's replication with it. Compared against what the
    DCS holds rather than what the server has loaded, so a re-run after a
    configured-but-not-yet-restarted node does not write the same value again.

    Returns (ok, value) where value is what the DCS should now say.
    """
    configured = configured_preload(executor, node, node_name=node_name)
    if not configured:
        # No DCS answer -- an older Patroni, or a scope that has not published
        # its config. The running value is the only thing left to build on,
        # and losing spock would be far worse than a redundant write.
        configured = pg_extensions.preloaded_libraries(executor, plan, node)

    wanted = list(configured)
    for library in libraries:
        if library not in wanted:
            wanted.append(library)
    value = ",".join(wanted)
    if wanted == configured:
        return True, value

    binary = patronictl_binary(executor, node=node_name or node.name)
    ok, output = executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} edit-config "
        f"{shlex.quote(node.scope)} --force "
        f"-s {shlex.quote('postgresql.parameters.shared_preload_libraries=' + value)}"
        f" 2>&1",
        node=node_name or node.name,
    )
    if not ok:
        return False, output.strip()

    # Verify rather than trust: an edit-config that is accepted and changes
    # nothing would otherwise be reported as success, and the failure would
    # surface much later as CREATE EXTENSION refusing to run.
    now = configured_preload(executor, node, node_name=node_name)
    if now and any(library not in now for library in libraries):
        return False, (f"edit-config was accepted but the DCS still says "
                       f"{', '.join(now) or 'nothing'}")
    return True, value


def preload_report(executor_for, plan, libraries):
    """Per node: what the DCS says, and what the server has loaded.

    The two differ exactly while a restart is outstanding, which is the state
    this whole operation has to be able to describe.
    """
    rows = []
    for node in plan.nodes:
        executor = executor_for(node)
        configured = configured_preload(executor, node)
        loaded = pg_extensions.preloaded_libraries(executor, plan, node)
        rows.append({
            "node": node.name,
            "configured": configured,
            "loaded": loaded,
            "missing_from_dcs": [l for l in libraries if l not in configured],
            "not_loaded": [l for l in libraries if l not in loaded],
        })
    return rows


def restart_member(executor, node, node_name=None, timeout=600):
    """Restart one member through Patroni, so the DCS stays in step."""
    binary = patronictl_binary(executor, node=node_name or node.name)
    return executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} restart "
        f"{shlex.quote(node.scope)} {shlex.quote(node.name)} --force",
        node=node_name or node.name, timeout=timeout,
    )


def pending_restart(executor, plan, node, node_name=None):
    """Settings that are set but not yet in force, as names.

    logging_collector is the one that matters here: PostgreSQL reads it only at
    startup, so a cluster that has been told to collect logs still will not
    until it is restarted.
    """
    code, output = pg_server_management.psql(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        "SELECT name FROM pg_settings WHERE pending_restart;",
        dbname=plan.db_name, node=node_name or node.name,
        tuples_only=True, check=False,
    )
    if code != 0:
        return []
    return [line.strip() for line in output.splitlines() if line.strip()]


def sync_settings(plan, node):
    """The DCS block governing one scope's replication mode.

    A scope is one Spock node plus its own standbys, so the mode is per scope:
    a leader may carry its own, otherwise the cluster's applies. Empty when
    replication is asynchronous, which is Patroni's default and needs nothing
    written — and empty, too, for a scope with no standby at all: there is
    nothing to replicate synchronously to, and under synchronous_mode_strict
    such a scope would refuse writes forever.
    """
    mode = normalise_sync_mode(getattr(node, "synchronous_mode", "")
                               or plan.synchronous_mode)
    if mode == SYNC_OFF or not node.standbys:
        return {}

    count = (getattr(node, "synchronous_node_count", 0)
             or plan.synchronous_node_count or 1)
    settings = {"synchronous_mode": mode, "synchronous_node_count": int(count)}
    if plan.synchronous_mode_strict:
        # Without this Patroni drops to asynchronous when no standby is
        # available, so writes continue but are no longer guaranteed to be
        # replicated. With it they block instead.
        settings["synchronous_mode_strict"] = True
    return settings


def edge_sync_enabled(plan, node):
    """True when this Spock scope should commit synchronously to its peers.

    Edge-sync is a cluster-wide choice (plan.edge_sync), but it only applies to
    a Spock scope leader that actually has a peer to commit to: a standby reads
    its config from the DCS, and a lone node has no peer.
    """
    if getattr(plan, "edge_sync", "off") != "on" or not node.is_spock:
        return False
    return any(peer.name != node.name for peer in plan.spock_nodes)


def edge_sync_members(plan, node):
    """The synchronous_standby_names members for one Spock scope, in order.

    A commit on this node waits on the walsenders feeding its peers' apply
    workers. That connection's application_name is the subscription where THIS
    node is the provider — sub_<node>_<peer> (spock.gen_sub_name) — so those are
    the names Postgres matches. Any physical standby of the scope is folded in
    first, so one quorum covers both the local replica and the remote edges.
    """
    from aspects.spock_management import sub_name

    members = list(node.standbys)
    for peer in plan.spock_nodes:
        if peer.name != node.name:
            members.append(sub_name(node.name, peer.name))
    return members


def edge_sync_parameters(plan, node):
    """postgresql.parameters edge-sync adds to a scope, or {} when it does not.

    Returns synchronous_standby_names (an ANY quorum over the scope's standbys
    and peers) and spock.synchronous_commit. The framework writes
    synchronous_standby_names directly *because* Patroni is not managing it:
    build_config must leave this scope's Patroni synchronous_mode off, or
    Patroni would overwrite the value. The quorum count is clamped to the number
    of members, so a cluster smaller than edge_sync_count still produces a
    value Postgres accepts rather than one that can never be satisfied.
    """
    if not edge_sync_enabled(plan, node):
        return {}
    members = edge_sync_members(plan, node)
    if not members:
        return {}
    count = max(1, min(int(getattr(plan, "edge_sync_count", 1) or 1),
                       len(members)))
    names = ", ".join(members)
    return {
        "synchronous_standby_names": f"ANY {count} ({names})",
        # PGC_POSTMASTER: read at startup, so it must be in place before the
        # server first starts. Set here, in the bootstrap parameters, it is.
        "spock.synchronous_commit": "on",
    }


def config_path(node_name):
    return f"{CONFIG_DIR}/{node_name}.yml"


def server_parameters(plan):
    """The GUCs every Spock node starts with, whoever runs the server.

    Patroni puts them in the scope's DCS; a cluster without Patroni
    (pg_instance) appends them to postgresql.conf. Either way they must be
    in place before the first start: logging_collector and
    shared_preload_libraries are read at startup, and a node that comes up
    without them needs a restart to pick them up.
    """
    parameters = pg_server_management.spock_guc_parameters(
        plan.pg_version or plan.pg_major, spock_major=plan.spock_major
    )
    parameters.update(logging_parameters(plan.log_parameters))
    # An extension that refuses to be loaded on demand has to be named
    # here, before the server first starts.
    extra = pg_extensions.preload_libraries(plan.pg_extensions)
    if extra:
        libraries = [parameters.get("shared_preload_libraries", "")]
        libraries += [name for name in extra
                      if name not in libraries[0].split(",")]
        parameters["shared_preload_libraries"] = ",".join(
            part for part in libraries if part)
    return parameters


def unit_name(node_name):
    return f"patroni-{node_name}"


def _find_binary(executor, name, hint):
    """Locate an executable on PATH, then at the usual absolute locations.

    The absolute fallbacks matter because a source build symlinks Patroni into
    /usr/local/bin, which is not always on a non-login shell's PATH.
    """
    found = executor.which(name)
    if found:
        return found
    for path in (f"/usr/bin/{name}", f"/usr/local/bin/{name}"):
        if executor.exists(path):
            return path
    raise RuntimeError(f"{executor.host}: {name} not found — {hint}")


def as_db_user(executor, user):
    """`sudo -n -u <user>`, valid even in an already-root session.

    sudo_prefix() is empty when the session is root, which is right for a plain
    privileged command but drops the -u target when the point is to step *down*
    to the postgres user.
    """
    return f"{executor.sudo_prefix() or 'sudo -n'} -u {shlex.quote(user)}"


def patroni_binary(executor, node=None):
    """Locate the patroni entry point."""
    return _find_binary(executor, "patroni", "is pgedge-patroni installed?")


def patronictl_binary(executor, node=None):
    """Locate patronictl, which every cluster query goes through."""
    return _find_binary(executor, "patronictl", "is pgedge-patroni installed?")


# ---------------------------------------------------------------------------
# Config rendering
# ---------------------------------------------------------------------------


def etcd3_settings(endpoints):
    """Turn etcd client URLs into the `etcd3` block Patroni expects.

    plan.etcd_endpoints holds full URLs because that is what curl and the
    health checks need. Patroni does not accept them: `etcd3.hosts` must be
    bare host:port, and the scheme is carried separately in `protocol`. Handing
    Patroni "http://localhost:2379" makes it build the endpoint
    "http://http://localhost:2379", which it then retries forever — the node
    starts, stays up, and never appears in the DCS.
    """
    hosts, protocol = [], "http"
    for endpoint in endpoints:
        parsed = urlsplit(endpoint if "//" in endpoint else f"//{endpoint}")
        if parsed.scheme == "https":
            protocol = "https"
        netloc = parsed.netloc or parsed.path
        if ":" not in netloc:
            netloc = f"{netloc}:{etcd_management.CLIENT_PORT}"
        hosts.append(netloc)

    settings = {"hosts": hosts}
    if protocol == "https":
        settings["protocol"] = protocol
    return settings


# Every logical slot Spock creates uses its own output plugin, on every node
# and in every database, so one pattern covers them all.
IGNORED_SLOTS = ({"type": "logical", "plugin": "spock_output"},)


def build_config(plan, node):
    """Render one node's Patroni configuration as a dict.

    Only scope leaders carry a `bootstrap` block. A standby joining an existing
    scope reads its parameters from the DCS, and a stale bootstrap block on a
    replica is a common source of drift between members.
    """
    is_leader = node.is_spock
    # Patroni validates connect_address and refuses loopback names: a peer
    # reading "localhost" out of the DCS would connect to itself.
    advertise = node.advertise_address or node.address

    config = {
        "scope": node.scope,
        "name": node.name,
        "namespace": NAMESPACE,
        "restapi": {
            "listen": f"0.0.0.0:{node.restapi_port}",
            "connect_address": f"{advertise}:{node.restapi_port}",
        },
        "etcd3": etcd3_settings(plan.etcd_endpoints),
    }

    if is_leader:
        parameters = server_parameters(plan)
        # Patroni renders postgresql.conf itself, so these belong in the DCS
        # parameters block rather than being appended to a file it will rewrite.
        dcs = {
            "ttl": DEFAULT_TTL,
            "loop_wait": DEFAULT_LOOP_WAIT,
            "retry_timeout": DEFAULT_RETRY_TIMEOUT,
            "maximum_lag_on_failover": MAX_LAG_ON_FAILOVER,
            "postgresql": {
                "use_pg_rewind": True,
                "use_slots": True,
                "parameters": parameters,
            },
            # Patroni drops any slot on the leader that it does not know
            # about and that nobody holds open. Spock's provider slots are
            # held open by the peers' apply workers, so they survive as long
            # as the mesh runs — but for the seconds after a crash restart or
            # a promotion, before a peer has retried, they are inactive and
            # unknown, and a heartbeat in that window deletes them. Then the
            # peer's subscription is down for good and the standby's copy
            # follows. Telling Patroni whose slots these are closes the race.
            "ignore_slots": list(IGNORED_SLOTS),
        }
        if node.standbys:
            # Permanent physical slots keep the leader from discarding WAL a
            # standby still needs while that standby is down.
            dcs["slots"] = {
                standby: {"type": "physical"} for standby in node.standbys
            }
        # Synchronous replication is a property of the scope, so it belongs
        # beside the slots. Patroni computes synchronous_standby_names from it
        # and rejects a hand-written one — which is exactly why edge-sync and
        # Patroni's synchronous_mode cannot both drive the GUC. When edge-sync
        # is on for this scope, the framework owns synchronous_standby_names
        # (written into the parameters above) and Patroni runs the scope
        # asynchronously, folding any physical standby into the edge quorum.
        edge_params = edge_sync_parameters(plan, node)
        if edge_params:
            parameters.update(edge_params)
        else:
            dcs.update(sync_settings(plan, node))

        config["bootstrap"] = {
            "dcs": dcs,
            "initdb": [
                {"encoding": pg_server_management.DEFAULT_ENCODING},
                "data-checksums",
                {"locale": "C"},
            ],
            "pg_hba": auth_setup.pg_hba_entries(
                plan.nodes, plan.db_user, cidrs=plan.extra_hba_cidrs
            ),
        }

    config["postgresql"] = {
        "listen": f"0.0.0.0:{node.pg_port}",
        "connect_address": f"{advertise}:{node.pg_port}",
        "data_dir": node.data_dir,
        "bin_dir": node.bin_dir,
        "pgpass": node.pgpass_file,
        "authentication": {
            "replication": {"username": plan.db_user, "password": plan.db_password},
            "superuser": {"username": plan.db_user, "password": plan.db_password},
            "rewind": {"username": plan.db_user, "password": plan.db_password},
        },
        "parameters": {
            "port": node.pg_port,
            # /tmp is included so a socket connection works even where the
            # packaged socket directory does not exist yet.
            "unix_socket_directories": "/var/run/postgresql,/tmp",
        },
        "pg_hba": auth_setup.pg_hba_entries(
            plan.nodes, plan.db_user, cidrs=plan.extra_hba_cidrs
        ),
    }

    if getattr(plan, "auto_repair_failover", False):
        # on_role_change runs on the member whose role changed, so the promoted
        # standby repairs the peers itself the moment it becomes primary.
        config["postgresql"]["callbacks"] = {
            "on_role_change": failover_callback.script_path(node.name),
        }

    config["tags"] = {
        "nofailover": False,
        "noloadbalance": False,
        "clonefrom": is_leader,
        "nosync": False,
    }
    return config


def render_yaml(config):
    header = "# Managed by pg-cluster-deployment — regenerated on every deploy\n"
    return header + yaml.safe_dump(config, sort_keys=False, default_flow_style=False)


def write_config(executor, plan, node, run_logger=None):
    """Write /etc/patroni/<node>.yml and the pgpass it points at."""
    executor.run(f"mkdir -p {CONFIG_DIR}", node=node.name)
    executor.run(f"chown {plan.db_user}:{plan.db_user} {CONFIG_DIR}", node=node.name)
    executor.run(f"chmod 750 {CONFIG_DIR}", node=node.name)

    # Patroni's own data dir must exist and belong to postgres before bootstrap;
    # initdb refuses to run into a root-owned directory. Never chown -R the
    # parent: it holds the other nodes, and ACE's directory.
    data_root.claim(executor, data_root.parent_of(node), plan.db_user,
                    node=node.name)
    executor.run(f"mkdir -p {shlex.quote(node.data_dir)}", node=node.name)
    executor.run(
        f"chown -R {plan.db_user}:{plan.db_user} "
        f"{shlex.quote(node.data_dir)}",
        node=node.name,
    )
    executor.run(f"chmod 700 {shlex.quote(node.data_dir)}", node=node.name)

    auth_setup.write_patroni_pgpass(
        executor, node.pgpass_file, plan.db_user, plan.db_password, node=node.name
    )

    content = render_yaml(build_config(plan, node))
    executor.write_file(
        node.config_file, content,
        owner=plan.db_user, mode="640", node=node.name,
    )
    # The config names the callback; without the script beside it, Patroni
    # logs a missing-file error on every role change.
    if getattr(plan, "auto_repair_failover", False):
        failover_callback.install(
            executor, plan, node,
            spock_name=failover_callback.spock_name_for(plan, node),
            run_logger=run_logger,
        )
    if run_logger:
        run_logger.node(node.name, f"patroni config written to {node.config_file}")
    return node.config_file


def check_binaries(executor, plan, node):
    """Can the database user actually run Patroni and PostgreSQL?

    Both run as that user, never as root. When the install tree is unreadable
    to it — a source build under a hardened umask, say — the unit starts, the
    exec fails, systemd restarts it, and nothing ever reaches the DCS. Asking
    directly costs one command and names the file. Returns a list of problems.
    """
    problems = []
    checks = [("patroni", None)]
    if node.bin_dir:
        checks.append(("postgres", f"{node.bin_dir}/postgres"))

    for label, path in checks:
        if path is None:
            try:
                path = patroni_binary(executor, node=node.name)
            except RuntimeError as exc:
                problems.append(str(exc))
                continue
        ok, output = executor.try_run(
            f"{shlex.quote(path)} --version", user=plan.db_user, node=node.name
        )
        if not ok:
            detail = (output or "").strip().splitlines()
            problems.append(
                f"{plan.db_user} cannot run {path}"
                + (f": {detail[-1].strip()}" if detail else "")
            )
            trace = permission_trace(executor, path, node=node.name)
            if trace:
                problems.append(trace)
    return problems


def permission_trace(executor, path, node=None):
    """Show why an exec was refused: the mode of every path component.

    "Permission denied" names the file, but the cause is usually a directory
    above it, the interpreter named in a shebang, or SELinux — none of which
    the error mentions. This walks the whole chain so the offending component
    is visible rather than guessed at. It uses only ls and awk: namei is not
    installed everywhere, and a diagnostic that itself fails is no use.
    """
    walk = (
        'walk() { echo "$1" | awk -F/ \'{p=""; for(i=2;i<=NF;i++){p=p"/"$i; print p}}\' '
        '| while read -r c; do ls -ld "$c" 2>/dev/null; done; }; '
    )
    script = (
        walk +
        'p=' + shlex.quote(path) + '; walk "$p"; '
        'sh=$(head -1 "$p" 2>/dev/null | sed -n \'s|^#!*[ ]*\\([^ ]*\\).*|\\1|p\'); '
        'if [ -n "$sh" ] && [ "$sh" != "$p" ]; then '
        '  echo "interpreter: $sh"; walk "$sh"; '
        '  r=$(readlink -f "$sh" 2>/dev/null); '
        '  if [ -n "$r" ] && [ "$r" != "$sh" ]; then echo "resolves to: $r"; walk "$r"; fi; '
        'fi; '
        'command -v getenforce >/dev/null 2>&1 && echo "selinux: $(getenforce)"'
    )
    _, output = executor.try_run(script, node=node)
    lines = [line.rstrip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return "  " + "\n  ".join(lines[:30])


def validate_config(executor, plan, node):
    """Run `patroni --validate-config` on a written config.

    Advisory only: it catches a malformed DCS block or an unreadable data
    directory in a second, where the same mistake otherwise shows up as a node
    that starts and then never registers. Returns a message, or "" when the
    config validates (or the check itself could not run).
    """
    try:
        binary = patroni_binary(executor, node=node.name)
    except RuntimeError:
        return ""

    # user= lets the executor build the step-down invocation itself.
    ok, output = executor.try_run(
        f"{binary} --validate-config {shlex.quote(node.config_file)} 2>&1",
        user=plan.db_user, node=node.name,
    )
    if ok:
        return ""
    return output.strip() or "patroni --validate-config reported a problem"


def write_service_unit(executor, plan, node):
    """Install a per-node systemd unit for Patroni."""
    binary = patroni_binary(executor, node=node.name)
    content = f"""# Managed by pg-cluster-deployment
[Unit]
Description=Patroni for PostgreSQL node {node.name} (scope {node.scope})
Documentation=https://patroni.readthedocs.io/
After=network-online.target etcd.service
Wants=network-online.target

[Service]
Type=simple
User={plan.db_user}
Group={plan.db_user}
# Patroni forks multiprocessing workers that inherit this cwd; it must be a
# directory the postgres user can read, or the workers die on startup.
WorkingDirectory=/tmp
Environment=PATH={node.bin_dir}:/usr/local/bin:/usr/bin:/bin
Environment=PGPASSFILE={node.pgpass_file}
ExecStart={binary} {node.config_file}
ExecReload=/bin/kill -s HUP $MAINPID
KillMode=process
KillSignal=SIGINT
TimeoutStartSec=300
TimeoutStopSec=60
Restart=on-failure
RestartSec=10
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
"""
    return service_management.write_unit(executor, unit_name(node.name), content,
                                         node=node.name)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


def port_conflict(executor, node):
    """Report anything already listening on this node's ports.

    Patroni fails the same way whether its REST port or its PostgreSQL port is
    taken: it starts, cannot bind, and never registers in the DCS. Saying so
    before the wait begins turns a silent timeout into an obvious cause.
    Returns a message, or "" when both ports are free.
    """
    if is_running(executor, node)[0]:
        return ""  # this node's own Patroni — a restart, not a conflict

    busy = []
    for label, port in (("patroni REST", node.restapi_port),
                        ("postgresql", node.pg_port)):
        ok, output = executor.try_run(
            f"(ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) "
            f"| grep -E '[:.]{port}[[:space:]]' | head -n 1",
            node=node.name,
        )
        if ok and output.strip():
            busy.append(f"{label} port {port}")

    if not busy:
        return ""
    return (
        f"{', '.join(busy)} on {node.host} already has a listener, and it is "
        f"not this node's Patroni. Patroni cannot bind it and will never reach "
        f"the DCS — stop whatever holds the port, or deploy with a different "
        f"--base-port / --base-restapi-port."
    )


def start(executor, plan, node, run_logger=None):
    """Start a node's Patroni instance, with a no-systemd fallback."""
    unit = unit_name(node.name)

    if service_management.has_systemd(executor, node=node.name):
        ok, output = service_management.start(executor, unit, node=node.name)
        if ok:
            return f"{unit} started via systemd"
        detail = service_management.journal(executor, unit, node=node.name)
        if run_logger:
            run_logger.warn(
                f"{node.name}: systemd start failed, falling back to a direct "
                f"launch\n{output.strip()}\n{detail}"
            )

    binary = patroni_binary(executor, node=node.name)
    log_path = f"/tmp/patroni_{node.name}.log"
    executor.try_run(
        f"nohup {as_db_user(executor, plan.db_user)} bash -c "
        f"'cd /tmp && exec {binary} {node.config_file}' "
        f"> {log_path} 2>&1 </dev/null &",
        node=node.name,
    )
    return f"patroni started directly (log {log_path})"


def restart_count(executor, node_name, node=None):
    """How many times systemd has restarted this node's Patroni unit."""
    _, output = executor.try_run(
        f"systemctl show -p NRestarts --value {shlex.quote(unit_name(node_name))} "
        f"2>/dev/null",
        node=node or node_name,
    )
    text = (output or "").strip().splitlines()
    try:
        return int(text[-1]) if text else 0
    except ValueError:
        return 0


def installed_units(executor, node=None):
    """Every patroni-<node>.service unit installed on a host."""
    _, output = executor.try_run(
        "systemctl list-unit-files 'patroni-*.service' --no-legend 2>/dev/null "
        "| awk '{print $1}'",
        node=node,
    )
    return sorted(
        line.strip() for line in output.splitlines()
        if line.strip().startswith("patroni-")
    )


def unit_node_name(unit):
    """'patroni-n1s1.service' -> 'n1s1'."""
    name = unit.strip()
    if name.endswith(".service"):
        name = name[: -len(".service")]
    return name[len("patroni-"):] if name.startswith("patroni-") else name


def remove_instance(executor, node_name, data_root="", node=None):
    """Delete one Patroni instance: unit, config, pgpass and data directory.

    Used against instances no longer in the plan. A leftover instance is not
    idle — it holds its scope's leader lock in the DCS, so a fresh node with
    the same scope joins it as a replica and never becomes the leader the
    deployment is waiting for.
    """
    unit = unit_name(node_name)
    stop(executor, node_name)
    executor.try_run(f"systemctl disable {shlex.quote(unit)} 2>/dev/null || true",
                     node=node)
    executor.try_run(f"rm -f /etc/systemd/system/{unit}.service", node=node)
    executor.try_run(f"rm -f {config_path(node_name)}", node=node)
    executor.try_run(f"rm -f /tmp/patroni_{node_name}.log", node=node)
    if data_root:
        executor.try_run(
            f"rm -rf {shlex.quote(data_root.rstrip('/'))}/{node_name}", node=node
        )
    executor.try_run("systemctl daemon-reload 2>/dev/null || true", node=node)
    return unit


def stop(executor, node_name):
    """Stop a node's Patroni instance without triggering a failover storm."""
    service_management.stop(executor, unit_name(node_name), node=node_name)
    executor.try_run(
        f"pkill -f "
        f"{service_management.process_pattern('patroni ' + config_path(node_name))}"
        f" 2>/dev/null || true",
        node=node_name,
    )


def logs(executor, node_name, lines=60):
    """Patroni's recent output, wherever it landed."""
    text = service_management.journal(executor, unit_name(node_name), lines=lines,
                                      node=node_name)
    if text and "No entries" not in text:
        return text
    _, output = executor.try_run(
        f"tail -n {lines} /tmp/patroni_{node_name}.log 2>/dev/null || true",
        node=node_name,
    )
    return output.strip()


def is_running(executor, node, systemd=None):
    """Is this node's Patroni process actually alive? Returns (alive, detail).

    Waiting is only worth doing while there is something left to wait for. A
    Patroni that exited, or that systemd is restarting in a loop, will never
    appear in the DCS no matter how long the caller blocks.
    """
    unit = unit_name(node.name)
    if systemd is None:
        systemd = service_management.has_systemd(executor, node=node.name)

    if systemd:
        _, output = executor.try_run(
            f"systemctl is-active {shlex.quote(unit)} 2>/dev/null || true",
            node=node.name,
        )
        state = (output.strip().splitlines() or ["unknown"])[-1].strip()
        if state in ("active", "activating", "reloading"):
            return True, f"{unit} is {state}"
        if state == "failed":
            return False, f"{unit} has failed"
        # 'inactive' right after a crash, or while systemd waits out RestartSec.
        return False, f"{unit} is {state or 'unknown'}"

    ok, _ = executor.try_run(
        f"pgrep -f "
        f"{service_management.process_pattern('patroni ' + node.config_file)}"
        f" >/dev/null 2>&1",
        node=node.name,
    )
    return ok, "patroni process running" if ok else "no patroni process is running"


def _dcs_error(executor, node):
    """patronictl's own complaint, for when it returns nothing usable.

    list_members() swallows errors by design — every caller polls it — so the
    diagnosis has to be asked for separately.
    """
    try:
        binary = patronictl_binary(executor, node=node.name)
    except RuntimeError as exc:
        return str(exc)
    _, output = executor.try_run(
        f"timeout 20 {binary} -c {node.config_file} list 2>&1 | tail -n 5",
        node=node.name,
    )
    return " / ".join(line.strip() for line in output.strip().splitlines() if line.strip())


def wait_for_role(executor, node, expected_roles, timeout=300, interval=5,
                  run_logger=None):
    """Block until a node reports one of `expected_roles` to the DCS.

    Roles come straight from patronictl: 'Leader', 'Replica', 'Sync Standby'.
    While the node stays invisible the wait keeps checking that Patroni is
    still running and asks its REST API directly, so a dead process or an
    unreachable DCS is reported within seconds instead of after the full
    timeout. Returns (ok, role, detail).
    """
    wanted = {role.lower() for role in expected_roles}
    leader_wanted = bool(wanted & {"leader", "master", "primary"})
    attempts = max(1, timeout // interval)
    systemd = service_management.has_systemd(executor, node=node.name)
    last_detail = ""
    usurped = 0
    # "activating" looks alive, and a unit that exits and is restarted every
    # RestartSec spends much of its time in exactly that state. The restart
    # counter is what tells the two apart.
    restarts_at_start = restart_count(executor, node.name) if systemd else 0

    for attempt in range(1, attempts + 1):
        members = list_members(executor, node, node_name=node.name)
        visible = False
        for member in members:
            if member.get("name") != node.name:
                continue
            visible = True
            role = (member.get("role") or "").lower()
            state = (member.get("state") or "").lower()
            if role in wanted and state in ("running", "streaming", "in archive recovery"):
                return True, member.get("role"), f"state={member.get('state')}"
            last_detail = f"role={member.get('role')} state={member.get('state')}"

        # A node that should lead its scope but is following someone else will
        # not change its mind: Patroni only promotes it if the lock owner goes
        # away. Waiting out the timeout just delays the same failure.
        if leader_wanted and visible:
            owner = next(
                (m.get("name") for m in members
                 if (m.get("role") or "").lower() in ("leader", "master", "primary")
                 and m.get("name") != node.name),
                None,
            )
            if owner:
                usurped += 1
                last_detail = (
                    f"scope {node.scope} is already led by {owner}, so {node.name} "
                    f"joined it as a replica. {owner} is not part of this "
                    f"deployment — remove it (./pg_deploy_cluster.sh --cleanup) "
                    f"or redeploy with --clean"
                )
                if usurped * interval >= 30:
                    return False, None, last_detail
            else:
                usurped = 0

        if not visible:
            # Check liveness every third poll: often enough to fail fast,
            # rarely enough not to triple the traffic to the host.
            if attempt == 1 or attempt % 3 == 0:
                alive, service_detail = is_running(executor, node, systemd=systemd)
                if not alive:
                    return False, None, (
                        f"patroni is not running on {node.host} — {service_detail}"
                    )
                if systemd:
                    restarts = restart_count(executor, node.name) - restarts_at_start
                    if restarts >= 3:
                        return False, None, (
                            f"{unit_name(node.name)} has restarted {restarts} times "
                            f"without registering — it is failing at startup. "
                            f"Check: journalctl -u {unit_name(node.name)} -n 50"
                        )
                rest = rest_health(executor, node, node_name=node.name)
                if rest:
                    last_detail = (
                        f"patroni is up on port {node.restapi_port} "
                        f"(state={rest.get('state')}, role={rest.get('role')}) "
                        f"but has not reached the DCS"
                    )
                else:
                    last_detail = (
                        _dcs_error(executor, node)
                        or f"no answer from patroni on port {node.restapi_port}"
                    )

        if run_logger and attempt % 6 == 0:
            run_logger.info(
                f"    waiting for {node.name} to reach "
                f"{'/'.join(expected_roles)} ({attempt * interval}s) — "
                f"{last_detail or 'not yet visible in the DCS'}"
            )
        executor.try_run(f"sleep {interval}", node=node.name)

    return False, None, last_detail or "node never appeared in patronictl output"


# ---------------------------------------------------------------------------
# Inspection
# ---------------------------------------------------------------------------


def list_members(executor, node, node_name=None):
    """Members of a node's scope, normalised to lowercase keys.

    Uses patronictl's JSON output; the table format changes between Patroni
    releases and is not worth parsing.
    """
    try:
        binary = patronictl_binary(executor, node=node_name)
    except RuntimeError:
        return []

    ok, output = executor.try_run(
        f"timeout 20 {binary} -c {node.config_file} list -f json 2>/dev/null",
        node=node_name,
    )
    if not ok or not output.strip():
        return []

    try:
        raw = json.loads(output.strip())
    except json.JSONDecodeError:
        return []

    members = []
    for entry in raw if isinstance(raw, list) else []:
        members.append(
            {
                "name": entry.get("Member") or entry.get("member"),
                "host": entry.get("Host") or entry.get("host"),
                "role": entry.get("Role") or entry.get("role"),
                "state": entry.get("State") or entry.get("state"),
                "timeline": entry.get("TL") or entry.get("tl"),
                "lag_mb": entry.get("Lag in MB", entry.get("lag_in_mb")),
                "cluster": entry.get("Cluster") or node.scope,
            }
        )
    return members


def cluster_status(executor, node, node_name=None):
    """One scope's state, shaped for the dashboard."""
    members = list_members(executor, node, node_name=node_name)
    leader = next(
        (m for m in members if (m.get("role") or "").lower() == "leader"), None
    )
    return {
        "scope": node.scope,
        "members": members,
        "leader": leader.get("name") if leader else None,
        "leader_host": leader.get("host") if leader else None,
        "member_count": len(members),
        "healthy": bool(leader) and all(
            (m.get("state") or "").lower() in ("running", "streaming")
            for m in members
        ),
    }


def rest_health(executor, node, node_name=None):
    """Ask a node's REST API directly — works even when the DCS is unreachable."""
    ok, output = executor.try_run(
        f"curl -fsS --max-time 5 http://127.0.0.1:{node.restapi_port}/patroni "
        f"2>/dev/null",
        node=node_name,
    )
    if not ok or not output.strip():
        return None
    try:
        return json.loads(output.strip())
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def apply_sync_settings(executor, plan, node, node_name=None):
    """Push this scope's replication mode into a running cluster's DCS.

    bootstrap.dcs is read once, when the scope is first created; everything
    after that has to go through patronictl edit-config. Returns (ok, detail);
    a scope that is asynchronous has its settings cleared rather than left
    behind. Patroni applies the change on its next HA loop.
    """
    settings = sync_settings(plan, node)
    if settings:
        pairs = [f"{key}={str(value).lower() if isinstance(value, bool) else value}"
                 for key, value in settings.items()]
    else:
        # `key=null` is how patronictl removes a key from the DCS config.
        pairs = ["synchronous_mode=off"]

    binary = patronictl_binary(executor, node=node_name)
    arguments = " ".join(f"-s {shlex.quote(pair)}" for pair in pairs)
    ok, output = executor.try_run(
        f"{binary} -c {shlex.quote(node.config_file)} edit-config "
        f"{shlex.quote(node.scope)} --force {arguments} 2>&1",
        node=node_name,
    )
    return ok, output.strip()


def describe_sync(plan, node):
    """One line saying how this scope replicates, for a log or a report."""
    settings = sync_settings(plan, node)
    if not settings:
        return f"{node.scope}: asynchronous replication"
    strict = " (strict: writes block when no standby is available)" \
        if settings.get("synchronous_mode_strict") else \
        " (falls back to asynchronous when no standby is available)"
    return (f"{node.scope}: {settings['synchronous_mode']} synchronous "
            f"replication, {settings['synchronous_node_count']} synchronous "
            f"standby(s){strict}")


def switchover(executor, node, candidate, node_name=None):
    """Planned role change within a scope (no data loss)."""
    binary = patronictl_binary(executor, node=node_name)
    return executor.try_run(
        f"{binary} -c {node.config_file} switchover {node.scope} "
        f"--candidate {candidate} --force",
        node=node_name,
    )


def failover(executor, node, candidate, node_name=None):
    """Force a role change even when the current leader looks healthy."""
    binary = patronictl_binary(executor, node=node_name)
    return executor.try_run(
        f"{binary} -c {node.config_file} failover {node.scope} "
        f"--candidate {candidate} --force",
        node=node_name,
    )


def reinitialise(executor, node, member, node_name=None):
    """Rebuild a member from the current leader."""
    binary = patronictl_binary(executor, node=node_name)
    return executor.try_run(
        f"{binary} -c {node.config_file} reinit {node.scope} {member} --force",
        node=node_name,
    )


def remove_scope(executor, node, node_name=None):
    """Delete a scope's keys from the DCS.

    A redeploy that reuses a scope name inherits the old cluster's leader key
    and system identifier, and every new member then refuses to start.
    """
    binary = patronictl_binary(executor, node=node_name)
    return executor.try_run(
        f"printf '%s\\nYes I am aware\\n' {shlex.quote(node.scope)} | "
        f"{binary} -c {node.config_file} remove {node.scope} 2>&1 || true",
        node=node_name,
    )
