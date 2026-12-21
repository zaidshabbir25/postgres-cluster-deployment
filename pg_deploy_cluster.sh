#!/usr/bin/env bash
#
# pg_deploy_cluster.sh — deploy an n-node PostgreSQL cluster with Patroni + Spock.
#
# With no arguments it asks the questions that decide a deployment (which
# machines to use, packages or source build, how many nodes, which PostgreSQL
# version, which nodes get a standby) and then hands off to deployment/cli.py.
# Pass any flag and it skips the prompts entirely, which is what CI should do.
#
#   ./pg_deploy_cluster.sh
#   ./pg_deploy_cluster.sh --nodes 3 --pg-major 17 --standby n1,n2
#   ./pg_deploy_cluster.sh --mode source --pg-version 17.11 --spock-branch main
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

VENV_DIR="${PG_CLUSTER_VENV:-$SCRIPT_DIR/venv}"
INVENTORY="${PG_CLUSTER_INVENTORY:-$SCRIPT_DIR/configuration/inventory.json}"

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

if [[ -t 1 ]]; then
  BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; YELLOW=$'\033[33m'
  GREEN=$'\033[32m'; RESET=$'\033[0m'
else
  BOLD=""; DIM=""; RED=""; YELLOW=""; GREEN=""; RESET=""
fi

say()  { printf '%s\n' "$*"; }
info() { printf '%s\n' "${DIM}$*${RESET}"; }
warn() { printf '%s\n' "${YELLOW}WARN  $*${RESET}" >&2; }
die()  { printf '%s\n' "${RED}ERROR $*${RESET}" >&2; exit 1; }
rule() { printf '%s\n' "${DIM}------------------------------------------------------------${RESET}"; }

usage() {
  cat <<'USAGE'
Usage: ./pg_deploy_cluster.sh [options]

Run with no options for the interactive prompts.

Topology
  --topology NAME           deploy a named shape from configuration/topologies.json
                            instead of answering the wizard. Any flag after it
                            overrides that part of it.
  --list-topologies         show the shapes that file defines, and exit

  --nodes N                 number of Spock (multi-master) nodes           [2]
  --no-patroni              run without Patroni and etcd: every node is a
                            plain PostgreSQL server started with pg_ctl, so
                            no standbys and no automatic failover
  --standby n1[,n2]         Spock nodes that get a Patroni standby
  --sync-mode async|sync|quorum
                            how a node replicates to its standby: async can
                            lose recent commits on failover, sync waits for
                            the standby to confirm them                [async]
  --sync-count N            synchronous standbys per node                  [1]
  --sync-strict             refuse writes while no standby is available,
                            instead of falling back to async
  --cluster NAME            cluster name, used for Patroni scopes          [pgedge]

Deployment method
  --mode packages|source    native pgEdge packages, or build from source   [packages]
  --channel release|staging|daily
                            pgEdge repository channel (packages mode)      [release]
  --spock-branch BRANCH     Spock git branch (source mode)
                            [v5_STABLE for spock50, main for spock60]
  --etcd-version V          etcd release to install (source mode)          [3.5.17]
  --jobs N                  make -j value (source mode)

Versions
  --pg-major N              PostgreSQL major version                       [17]
  --pg-version X.Y          exact version; required for --mode source
  --spock-major 50|60       Spock major version                            [50]
  --pg-extensions LIST      optional add-ons, comma-separated              [none]
                            pgedge-lolor, pgedge-snowflake, pgedge-ace,
                            postgis, or none. Each entry may say how it arrives
                            and what to build, as name:mode[@ref] —
                            pgedge-lolor:source@v1.2.0. The mode defaults to
                            --mode. ace is a command-line tool rather than an
                            in-database extension; postgis is upstream PostGIS,
                            pinned to the 3.6 series (newest 3.6.x when built).

Database
  --db-name NAME                                                           [postgres]
  --db-user NAME                                                           [postgres]
  --db-password PASS        default: $PG_CLUSTER_DB_PASSWORD, else postgres

Placement
  --base-port N             first PostgreSQL port on each host             [5432]
  --base-restapi-port N     first Patroni REST port on each host           [8008]
  --data-root PATH          parent of every node's data directory          [/var/lib/pgedge]
  --hba-cidr CIDR           extra network to allow in pg_hba (repeatable)

Behaviour
  --inventory PATH          host inventory                 [configuration/inventory.json]
  --clean                   wipe any previous deployment on these hosts first
  --skip-verify             skip the replication verification step
  --dry-run                 print the planned topology and exit
  -h, --help                this message

Growing a running cluster
  --add-node NAME           add one node to a deployed cluster and exit. Asks
                            for its role and PostgreSQL version unless the
                            flags below supply them.
  --role leader|standby     leader: a Spock node, cross-wired to every peer and
                            leading a scope of its own. standby: a physical
                            replica of one existing node.              [leader]
  --leader NODE             with --role standby, the node it follows
  --sync-mode async|sync|quorum
                            with --role standby, how its leader replicates to
                            it                                 [the cluster's]
  --sync-count N            with --role standby, synchronous standbys in that
                            scope                                          [1]
  --sync-strict             with --role standby and a synchronous mode, refuse
                            writes while no standby is available
  --pg-version X.Y          PostgreSQL for the new node; must match the cluster
                            or be newer. Not valid for a standby, which copies
                            its leader.                    [the cluster's]
  --spock-major 50|60       Spock major for the new node   [the cluster's]
  --spock-branch BRANCH     Spock git branch or tag to build, for a source-built
                            cluster  [the cluster's, or that major's default]
  --host NAME               host from the inventory to place it on
                            [a host with no Spock node yet]
  --source NODE             existing node to join through                [n1]

Cleanup
  --remove-node NAME        remove one node from a deployed cluster and exit.
                            A Spock node is un-wired from the mesh with
                            zodremove's spock.remove_node; a standby is dropped
                            from its scope after its synchronous requirement is
                            lowered. The rest of the cluster keeps serving.
  --wipe-data               with --remove-node, also delete its data directory,
                            Patroni config and systemd unit
  --drain-timeout N         with --remove-node, seconds to wait for its
                            outbound replication to catch up               [300]
  --force                   with --remove-node, continue past an unreachable
                            node, un-replicated WAL, or a failed un-wiring
  --yes                     with --remove-node or --cleanup, skip the prompt

  --add-component LIST      add pgedge-lolor, pgedge-snowflake, pgedge-ace or
                            postgis to a cluster that is already running, and
                            exit. Each entry may say how it arrives and what to
                            build, as name:mode[@ref]. lolor needs a restart to
                            take effect, which --restart does one node at a time.
  --restart                 with --add-component, restart the nodes that need it

  --health_check LIST       after a cluster is deployed, check each component
                            and exit. Comma-separated: spock, lolor, snowflake,
                            ace, upstream, or all. A component name runs both
                            the cases written for the running cluster and the
                            component's own suite, cloned fresh at the cluster's
                            ref (spock-upstream, lolor-upstream; either can be
                            named alone). Each works in its own directory under
                            /opt/pgedge/regression and is reported separately.
                            ace-integration (ACE's Go suite, in containers of
                            its own) runs only when named; it never reads the
                            deployed cluster. failover also runs only when
                            named: it stops the leader of a scope that has a
                            standby, checks the promotion (Spock slots, peers
                            retargeted, rows kept and replicating both ways),
                            then switches the scope back.
  --node NAME               with --health_check, the Spock node to run against
  --stop-on-failure         with --health_check, skip the remaining suites once
                            one fails
  --install-requirements    with --health_check, install what a suite needs and
                            the host lacks, where it is a package this tool can
                            name (the -devel/-dev files pg_regress comes with)
  --tests LIST              with --health_check, run only these cases of a suite
                            that has named ones (spock: basic, copy, ...)
  --test-timeout N          with --health_check, seconds one case may take
                            before it is called timed out                  [300]
  --pr LINK                 with --health_check, validate the Spock change the
                            cluster was deployed from: a pull request link or
                            number, or a commit or branch of pgEdge/spock. The
                            suites run, then Claude Code on this machine reads
                            the PR, reviews it and tries to break it on the
                            running cluster. Prints ALL GOOD, or every failure
                            and finding. Nothing is rebuilt
  --no-review               with --pr, only the suites; do not start Claude

  --cleanup                 scrub every host in the inventory and exit: Patroni
                            units, etcd state, data directories, cluster config
                            and saved state. Works after a failed deployment,
                            when there is no cluster state to remove.
  --purge                   with --cleanup, also uninstall the pgEdge packages
                            and repository

Keeping components current
  check_updates             list every installed component whose version is
                            behind what is now available, in a table of
                            component / installed version / latest version.
                            Packaged components are compared against the pgEdge
                            repository; source-built ones against the latest
                            release tag on their GitHub repository. Read-only.
  <component> upgrade       install or build the newer version of one component
                            (postgresql, spock, lolor, snowflake or ace) on
                            every host, then print the restart and extension-
                            update steps. Nothing is restarted for you.
                            Both take --cluster; check_updates also takes
                            --json and --no-refresh.

Other commands
  ./pg_cluster_ctl.sh       operate a deployed cluster:
                              node    list / add / remove / command / ssh / psql
                              spock   repsets, subscriptions, DDL, sequences
                              db      databases, GUCs, read-only, IO test
                              service Patroni / PostgreSQL / etcd control
                              package native package inventory and upgrades
                              app     pgbench and sample workloads
                              diff    do the nodes actually agree?
  ./pg_cluster_status.sh    health of a deployed cluster
  ./pg_dashboard.sh         live web dashboard
USAGE
}

# ---------------------------------------------------------------------------
# Virtualenv
# ---------------------------------------------------------------------------

ensure_venv() {
  if [[ -n "${VIRTUAL_ENV:-}" ]]; then
    info "Using the already-active virtualenv: $VIRTUAL_ENV"
  elif [[ -f "$VENV_DIR/bin/activate" ]]; then
    # shellcheck source=/dev/null
    source "$VENV_DIR/bin/activate"
    info "Activated $VENV_DIR"
  else
    command -v python3 >/dev/null 2>&1 || die "python3 is required but not installed."
    say "Creating a virtualenv in $VENV_DIR (first run only)..."
    python3 -m venv "$VENV_DIR" || die "could not create a virtualenv at $VENV_DIR"
    # shellcheck source=/dev/null
    source "$VENV_DIR/bin/activate"
    pip install --quiet --upgrade pip
    pip install --quiet -r "$SCRIPT_DIR/requirements.txt" \
      || die "could not install dependencies from requirements.txt"
    say "${GREEN}Dependencies installed.${RESET}"
  fi

  python3 - <<'PY' || die "dependencies are missing — run: pip install -r requirements.txt"
import importlib.util, sys
missing = [m for m in ("paramiko", "yaml") if not importlib.util.find_spec(m)]
if missing:
    print("missing modules: " + ", ".join(missing), file=sys.stderr)
    sys.exit(1)
PY
}

# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------

check_inventory() {
  # Non-interactive runs take the inventory as given; the prompts can build one.
  if [[ ! -f "$INVENTORY" ]]; then
    say ""
    warn "No inventory at $INVENTORY"
    say "The deployment needs to know which machines to use. Either run this"
    say "script with no flags and answer the host questions, or copy the"
    say "example and fill it in yourself:"
    say ""
    say "  cp configuration/inventory.example.json configuration/inventory.json"
    say "  \$EDITOR configuration/inventory.json"
    say ""
    exit 1
  fi
}

host_count() {
  python3 - "$INVENTORY" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print(0); sys.exit(0)
hosts = [h for h in data.get("hosts", []) if h.get("enabled") is not False]
print(len(hosts))
PY
}

show_hosts() {
  python3 - "$INVENTORY" <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception as exc:
    print(f"  (could not read the inventory: {exc})"); sys.exit(0)
hosts = [h for h in data.get("hosts", []) if h.get("enabled") is not False]
if not hosts:
    print("  (no enabled hosts)"); sys.exit(0)
for h in hosts:
    name = h.get("name") or h.get("host")
    desc = h.get("description") or ""
    print(f"  {name:<18} {h.get('host'):<20} {h.get('username','root'):<10} {desc}")
PY
}

distinct_machine_count() {
  # Hosts that are really the same box (same address) count once: ports, not
  # machines, are what separate nodes sharing one address.
  python3 - "$INVENTORY" <<'PYEOF'
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print(0); sys.exit(0)
seen = {
    (h.get("host") or h.get("address") or "").strip().lower()
    for h in data.get("hosts", [])
    if h.get("enabled") is not False
}
seen.discard("")
print(len(seen))
PYEOF
}

write_inventory() {
  # write_inventory <host-spec>...  where each spec is
  #   name|address|username|ssh_port|key_file|local
  # The defaults block is carried over from the existing inventory when there
  # is one, so answering the host questions again does not reset the rest.
  python3 - "$INVENTORY" "$SCRIPT_DIR/configuration/inventory.example.json" "$@" <<'PYEOF'
import json, os, shutil, sys

target, example = sys.argv[1], sys.argv[2]

defaults = {}
for source in (target, example):
    if not os.path.exists(source):
        continue
    try:
        defaults = json.load(open(source)).get("defaults") or {}
    except Exception:
        defaults = {}
    if defaults:
        break

hosts = []
for spec in sys.argv[3:]:
    name, address, username, ssh_port, key_file, local = spec.split("|")
    entry = {
        "name": name,
        "host": address,
        "username": username,
        "enabled": True,
    }
    if local == "yes":
        entry["local"] = True
    else:
        entry["key_file"] = key_file
        entry["port"] = int(ssh_port or 22)
    hosts.append(entry)

if os.path.exists(target):
    shutil.copy2(target, target + ".bak")

payload = {
    "_comment": "Written by ./pg_deploy_cluster.sh. Edit it by hand or answer "
                "the host questions again; the previous file is kept as "
                "inventory.json.bak.",
    "defaults": defaults,
    "hosts": hosts,
}
os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
with open(target, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=2)
    handle.write("\n")
PYEOF
}

cluster_facts() {
  # cluster_facts [name] ->
  #   "<cluster>|<pg version>|<spock nodes>|<all nodes>|<mode>|<spock major>|<branch>|<ha>"
  # Empty when nothing is deployed yet.
  python3 - "${1:-}" <<'PYEOF'
import sys
from aspects import state
from aspects.source_build import default_spock_branch
try:
    name = sys.argv[1] or state.latest_cluster()
    if not name:
        raise SystemExit(0)
    plan, _ = state.load(name)
except Exception:
    raise SystemExit(0)
print("|".join([
    name,
    plan.pg_version or plan.pg_major,
    ",".join(n.name for n in plan.spock_nodes),
    ",".join(n.name for n in plan.nodes),
    plan.deploy_mode,
    str(plan.spock_major),
    # A packaged cluster has no recorded branch, but it still has the one its
    # Spock major defaults to -- which is the ref the regression suites use.
    # Reporting a literal "main" here contradicted them.
    ((plan.source_build or {}).get("spock_branch")
     or default_spock_branch(str(plan.spock_major))),
    # "patroni" or "none"; a state file from before the field means patroni.
    getattr(plan, "ha", "patroni") or "patroni",
]))
PYEOF
}

pg_major_of() {
  # pg_major_of 19beta3 -> 19. Shares pg_server_management's parsing so the
  # prompt and the deployment agree on what "the same major" means.
  python3 - "$1" <<'PYEOF'
import sys
try:
    from aspects.pg_server_management import major_of
except Exception:
    print(sys.argv[1].split(".")[0])
else:
    print(major_of(sys.argv[1]))
PYEOF
}

default_spock_branch() {
  # The branch a Spock major is developed on, straight from source_build so the
  # prompt and the build cannot drift apart.
  python3 - "$1" <<'PYEOF'
import sys
try:
    from aspects.source_build import default_spock_branch
except Exception:
    print("main")
else:
    print(default_spock_branch(sys.argv[1]))
PYEOF
}

ask_sync_mode() {
  # Sets SYNC_MODE / SYNC_COUNT / SYNC_STRICT from the answers. Only worth
  # asking where a standby exists: a scope with none replicates to nobody.
  #   $1 = how many standbys the answer applies to (for the count question)
  local standby_count="${1:-1}"
  say "   ${DIM}A standby can be asynchronous or synchronous. Asynchronous never"
  say "   makes a commit wait, but a failover can lose the last few. Synchronous"
  say "   holds each commit until the standby confirms it — no loss, at the cost"
  say "   of a round trip per write.${RESET}"
  say ""
  if [[ "$(ask_choice "   Synchronous replication to the standby? (y/n)" "n" y n)" != "y" ]]; then
    SYNC_MODE="async"
    say ""
    return 0
  fi
  SYNC_MODE="sync"
  if (( standby_count > 1 )); then
    SYNC_COUNT="$(ask_int "   How many standbys must confirm each commit" "1" 1 "$standby_count")"
  else
    SYNC_COUNT=1
  fi
  say ""
  say "   ${DIM}If the standby is down, Patroni normally falls back to asynchronous"
  say "   so writes keep flowing. Strict mode refuses writes instead, which"
  say "   guarantees durability and costs availability.${RESET}"
  if [[ "$(ask_choice "   Refuse writes when no standby is available? (y/n)" "n" y n)" == "y" ]]; then
    SYNC_STRICT=true
  fi
  say ""
}

published_pg_versions() {
  # published_pg_versions <major> -> the versions on the PostgreSQL source
  # mirror, oldest first, one per line. Silent when there is no network: the
  # prompt then accepts what it is given and the build reports any 404.
  python3 - "$1" <<'PYEOF'
import sys
from urllib.request import urlopen
try:
    from aspects.source_build import PG_SOURCE_INDEX, parse_source_index
    with urlopen(PG_SOURCE_INDEX, timeout=15) as response:
        html = response.read().decode("utf-8", "replace")
    print("\n".join(parse_source_index(html, sys.argv[1])))
except Exception:
    pass
PYEOF
}

version_at_least() {
  # version_at_least <candidate> <minimum>
  #   0 = candidate is the same or newer
  #   1 = candidate is older
  #   2 = could not compare here — say nothing and let the deployment decide,
  #       which is the only place the rule has to hold
  # Shares pg_server_management's comparison so the prompt and the deployment
  # agree on what counts as newer.
  python3 - "$1" "$2" <<'PYEOF'
import sys
try:
    from aspects.pg_server_management import is_at_least
except Exception:
    sys.exit(2)
sys.exit(0 if is_at_least(sys.argv[1], sys.argv[2]) else 1)
PYEOF
}

# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------

ask() {
  # ask <prompt> <default> -> echoes the answer on stdout.
  # bash sends `read -p` prompts to stderr, so command substitution around this
  # captures the answer alone. Reading from stdin (not /dev/tty) keeps the
  # prompts scriptable: answers can be piped in for a rehearsal or a test.
  local prompt="$1" default="${2:-}" reply
  if [[ -n "$default" ]]; then
    read -r -p "$prompt [$default]: " reply || true
    printf '%s' "${reply:-$default}"
  else
    read -r -p "$prompt: " reply || true
    printf '%s' "$reply"
  fi
}

ask_choice() {
  # ask_choice <prompt> <default> <valid...> -> echoes a validated answer
  local prompt="$1" default="$2"; shift 2
  local valid=("$@") reply
  while true; do
    reply="$(ask "$prompt" "$default")"
    for option in "${valid[@]}"; do
      [[ "$reply" == "$option" ]] && { printf '%s' "$reply"; return 0; }
    done
    warn "Enter one of: ${valid[*]}"
  done
}

ask_int() {
  # ask_int <prompt> <default> <min> <max>
  local prompt="$1" default="$2" min="$3" max="$4" reply
  while true; do
    reply="$(ask "$prompt" "$default")"
    if [[ "$reply" =~ ^[0-9]+$ ]] && (( reply >= min && reply <= max )); then
      printf '%s' "$reply"; return 0
    fi
    warn "Enter a whole number between $min and $max."
  done
}

topology_flags() {
  # topology_flags <name> -> the flags that shape is equivalent to, one per
  # line. Non-zero with the reason on stderr when the name or the file is bad.
  python3 - "$1" <<'PYEOF'
import sys
from aspects import topology_presets
try:
    definition = topology_presets.get(sys.argv[1])
except topology_presets.TopologyError as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(1)
print("\n".join(topology_presets.to_flags(definition)))
PYEOF
}

topology_hosts() {
  # topology_hosts <name> -> "host_source|inventory_file". The hosts group is
  # the one part of a topology that cannot be expressed as a flag: it decides
  # which inventory the rest of the flags are applied to.
  python3 - "$1" <<'PYEOF'
import sys
from aspects import topology_presets
definition = topology_presets.get(sys.argv[1])
print("%s|%s" % (definition.get("host_source", "inventory"),
                 definition.get("inventory_file", "")))
PYEOF
}

topology_describe() {
  python3 - "$1" <<'PYEOF'
import sys
from aspects import topology_presets
definition = topology_presets.get(sys.argv[1])
print("\n".join(topology_presets.describe(sys.argv[1], definition)))
PYEOF
}

list_topologies() {
  python3 - <<'PYEOF'
import textwrap

from aspects import topology_presets

topologies = topology_presets.load()
# The names have grown; a fixed column pushed the longest one's description
# onto a ragged second start. The first sentence is the listing — the rest of
# the description is what --topology prints before it deploys.
width = max((len(name) for name in topologies), default=0)
for name, definition in topologies.items():
    summary = (definition.get("description", "").strip().split(". ") or [""])[0]
    summary = summary.rstrip(".") + "."
    body = textwrap.wrap(summary, 78 - width) or [""]
    print(f"  {name:<{width}}  {body[0]}")
    for line in body[1:]:
        print(f"  {'':<{width}}  {line}")
PYEOF
}

# ---------------------------------------------------------------------------
# Argument parsing — any flag turns off the prompts
# ---------------------------------------------------------------------------

INTERACTIVE=true
INVENTORY_EXPLICIT=false
ARGS=()
DRY_RUN=false
CLEANUP=false
CLEANUP_ARGS=()
ADD_NODE=""
HEALTH_CHECK=""
HEALTH_PR=""
HEALTH_ARGS=()
ADD_COMPONENT=""
COMPONENT_ARGS=()
TOPOLOGY=""
LIST_TOPOLOGIES=false
PG_EXTENSIONS=""
REMOVE_NODE=""
REMOVE_ARGS=()
ASSUME_YES=false
NODE_ARGS=()
NODE_ROLE=""
NODE_LEADER=""
NODE_PG_VERSION=""
NODE_SPOCK_MAJOR=""
NODE_SPOCK_BRANCH=""
SYNC_MODE=""
SYNC_COUNT=""
SYNC_STRICT=false
CLUSTER_NAME=""
NO_PATRONI=false
CHECK_UPDATES=false
UPGRADE_COMPONENT=""
UPDATE_ARGS=()

# Positional update verbs: `check_updates`, and `<component> upgrade`. These are
# commands rather than flags, so they are recognised before the flag parser and
# consume their own (small) set of options, bypassing the deployment flags.
if [[ "${1:-}" == "check_updates" || "${1:-}" == "check-updates" ]]; then
  CHECK_UPDATES=true; INTERACTIVE=false; shift
elif [[ $# -ge 2 && "${2:-}" == "upgrade" && "${1:-}" != -* ]]; then
  UPGRADE_COMPONENT="$1"; INTERACTIVE=false; shift 2
fi

if [[ "$CHECK_UPDATES" == true || -n "$UPGRADE_COMPONENT" ]]; then
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --cluster) [[ $# -ge 2 ]] || die "--cluster needs a value"
                 CLUSTER_NAME="$2"; shift 2 ;;
      --inventory) [[ $# -ge 2 ]] || die "--inventory needs a value"
                   INVENTORY="$2"; INVENTORY_EXPLICIT=true; shift 2 ;;
      --db-password) [[ $# -ge 2 ]] || die "--db-password needs a value"
                     UPDATE_ARGS+=("$1" "$2"); shift 2 ;;
      --json|--no-refresh) UPDATE_ARGS+=("$1"); shift ;;
      *) die "unknown option for an update command: $1 (try --help)" ;;
    esac
  done
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --inventory) INVENTORY="$2"; INVENTORY_EXPLICIT=true
                 ARGS+=("--inventory" "$2"); INTERACTIVE=false; shift 2 ;;
    --dry-run) DRY_RUN=true; ARGS+=("--dry-run"); INTERACTIVE=false; shift ;;
    --cleanup) CLEANUP=true; INTERACTIVE=false; shift ;;
    --purge) CLEANUP_ARGS+=("$1"); shift ;;
    --yes) CLEANUP_ARGS+=("$1"); ASSUME_YES=true; shift ;;
    --add-node)
      [[ $# -ge 2 ]] || die "--add-node needs a node name (e.g. --add-node n3)"
      ADD_NODE="$2"; INTERACTIVE=false; shift 2 ;;
    --topology)
      [[ $# -ge 2 ]] || die "--topology needs a name (see --list-topologies)"
      TOPOLOGY="$2"; INTERACTIVE=false; shift 2 ;;
    --list-topologies)
      # Handled after ensure_venv, like every other mode: the helper imports
      # from the repository and needs the virtualenv on PATH first.
      LIST_TOPOLOGIES=true; INTERACTIVE=false; shift ;;
    --add-component)
      [[ $# -ge 2 ]] || die "--add-component needs a component list (e.g. pgedge-lolor,pgedge-ace)"
      ADD_COMPONENT="$2"; INTERACTIVE=false; shift 2 ;;
    --restart)
      COMPONENT_ARGS+=("$1"); shift ;;
    --health_check|--health-check)
      [[ $# -ge 2 ]] || die "--health_check needs a component list (e.g. spock,lolor,snowflake,ace, or all)"
      HEALTH_CHECK="$2"; INTERACTIVE=false; shift 2 ;;
    --node|--tests|--test-timeout|--stop-on-failure|--install-requirements)
      if [[ "$1" == "--stop-on-failure" || "$1" == "--install-requirements" ]]; then
        HEALTH_ARGS+=("$1"); shift
      else
        [[ $# -ge 2 ]] || die "--node needs a node name"
        HEALTH_ARGS+=("$1" "$2"); shift 2
      fi ;;
    --pr|--PR)
      [[ $# -ge 2 ]] || die "--pr needs a pull request link or number (e.g. --pr https://github.com/pgEdge/spock/pull/626)"
      HEALTH_PR="$2"; HEALTH_ARGS+=("--pr" "$2"); shift 2 ;;
    --no-review)
      HEALTH_ARGS+=("$1"); shift ;;
    --remove-node)
      [[ $# -ge 2 ]] || die "--remove-node needs a node name (e.g. --remove-node n3)"
      REMOVE_NODE="$2"; INTERACTIVE=false; shift 2 ;;
    --wipe-data|--force)
      REMOVE_ARGS+=("$1"); shift ;;
    --drain-timeout)
      [[ $# -ge 2 ]] || die "--drain-timeout needs a value in seconds"
      REMOVE_ARGS+=("$1" "$2"); shift 2 ;;
    --host|--source|--role|--leader)
      [[ $# -ge 2 ]] || die "$1 needs a value"
      [[ "$1" == "--role" ]]   && NODE_ROLE="$2"
      [[ "$1" == "--leader" ]] && NODE_LEADER="$2"
      NODE_ARGS+=("$1" "$2"); shift 2 ;;
    --sync-mode|--sync-count)
      [[ $# -ge 2 ]] || die "$1 needs a value"
      [[ "$1" == "--sync-mode" ]]  && SYNC_MODE="$2"
      [[ "$1" == "--sync-count" ]] && SYNC_COUNT="$2"
      shift 2 ;;
    --sync-strict) SYNC_STRICT=true; shift ;;
    --no-patroni) NO_PATRONI=true; ARGS+=("$1"); INTERACTIVE=false; shift ;;
    --clean|--skip-verify|--json)
      ARGS+=("$1"); INTERACTIVE=false; shift ;;
    --pg-extensions)
      [[ $# -ge 2 ]] || die "--pg-extensions needs a value (e.g. pgedge-lolor,pgedge-snowflake, or none)"
      PG_EXTENSIONS="$2"; ARGS+=("$1" "$2"); INTERACTIVE=false; shift 2 ;;
    --nodes|--standby|--cluster|--mode|--channel|--spock-branch|--etcd-version|\
    --jobs|--pg-major|--pg-version|--spock-major|--db-name|--db-user|--db-password|\
    --base-port|--base-restapi-port|--data-root|--hba-cidr|--zodan-sql)
      [[ $# -ge 2 ]] || die "$1 needs a value"
      [[ "$1" == "--cluster" ]] && CLUSTER_NAME="$2"
      [[ "$1" == "--pg-version" ]] && NODE_PG_VERSION="$2"
      [[ "$1" == "--spock-major" ]] && NODE_SPOCK_MAJOR="$2"
      [[ "$1" == "--spock-branch" ]] && NODE_SPOCK_BRANCH="$2"
      ARGS+=("$1" "$2"); INTERACTIVE=false; shift 2 ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
done

ensure_venv
[[ "$INTERACTIVE" == true ]] || check_inventory

# ---------------------------------------------------------------------------
# Cleanup — a mode of its own, not a deployment
# ---------------------------------------------------------------------------

if [[ "$LIST_TOPOLOGIES" == true ]]; then
  say ""
  say "${BOLD}Cluster topologies in configuration/topologies.json${RESET}"
  rule
  list_topologies || die "could not read configuration/topologies.json"
  rule
  say ""
  say "${DIM}Deploy one with: ./pg_deploy_cluster.sh --topology <name>"
  say "A flag after it wins, so --topology 3-node --pg-major 18 is the"
  say "3-node shape on PostgreSQL 18.${RESET}"
  exit 0
fi

if [[ "$CHECK_UPDATES" == true ]]; then
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found — deploy one before checking for updates"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  say ""
  say "${BOLD}Checking for component updates — cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   PostgreSQL : $FACT_PG"
  say "   Spock      : spock${FACT_SPOCK_MAJOR}"
  say "   Install    : $FACT_MODE"
  rule
  say ""
  say "${DIM}Packaged components are checked against the configured pgEdge"
  say "repository; source-built ones against the latest release tag on their"
  say "GitHub repository. Nothing is changed.${RESET}"
  say ""

  exec python3 -m deployment.cli check-updates \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${UPDATE_ARGS[@]+"${UPDATE_ARGS[@]}"}"
fi

if [[ -n "$UPGRADE_COMPONENT" ]]; then
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found — deploy one before upgrading a component"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  say ""
  say "${BOLD}Upgrading $UPGRADE_COMPONENT on cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   PostgreSQL : $FACT_PG"
  say "   Spock      : spock${FACT_SPOCK_MAJOR}"
  say "   Install    : $FACT_MODE"
  rule
  say ""
  say "${DIM}The newer version is installed or built on every host. It does not"
  say "take effect until PostgreSQL restarts — which this does not do for you:"
  say "the command prints the restart and extension-update steps when it is"
  say "done.${RESET}"
  say ""

  exec python3 -m deployment.cli upgrade-component \
    --component "$UPGRADE_COMPONENT" \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${UPDATE_ARGS[@]+"${UPDATE_ARGS[@]}"}"
fi

if [[ -n "$TOPOLOGY" ]]; then
  [[ -z "$ADD_NODE$REMOVE_NODE$HEALTH_CHECK$ADD_COMPONENT" ]] \
    || die "--topology deploys a cluster; it does not combine with the operations that change one"
  [[ "$CLEANUP" == false ]] || die "--topology and --cleanup do opposite things; pick one"

  # Where it runs is settled before the flags are, because a topology that
  # says "this machine only" has to have an inventory to deploy onto before
  # --inventory is appended below. A --inventory that was actually typed wins
  # over either, like every other flag.
  if [[ "$INVENTORY_EXPLICIT" == false ]]; then
    TOPOLOGY_HOSTS="$(topology_hosts "$TOPOLOGY")" \
      || die "could not read topology '$TOPOLOGY' — run --list-topologies to see what is defined"
    IFS='|' read -r TOPOLOGY_HOST_SOURCE TOPOLOGY_INVENTORY <<<"$TOPOLOGY_HOSTS"
    if [[ "$TOPOLOGY_HOST_SOURCE" == "localhost" ]]; then
      # Its own file, never the real inventory: a sandbox topology should not
      # cost someone the host list they spent an afternoon on.
      INVENTORY="$SCRIPT_DIR/configuration/inventory.local.json"
      write_inventory "local|localhost|$(id -un)|22||yes"
    elif [[ -n "$TOPOLOGY_INVENTORY" ]]; then
      [[ "$TOPOLOGY_INVENTORY" == /* ]] \
        && INVENTORY="$TOPOLOGY_INVENTORY" \
        || INVENTORY="$SCRIPT_DIR/$TOPOLOGY_INVENTORY"
    fi
  fi

  TOPOLOGY_FLAGS=()
  while IFS= read -r flag; do
    [[ -n "$flag" ]] && TOPOLOGY_FLAGS+=("$flag")
  done < <(topology_flags "$TOPOLOGY")
  (( ${#TOPOLOGY_FLAGS[@]} > 0 )) \
    || die "could not read topology '$TOPOLOGY' — run --list-topologies to see what is defined"

  say ""
  say "${BOLD}Topology '$TOPOLOGY'${RESET}"
  rule
  topology_describe "$TOPOLOGY"
  rule
  say ""

  # The topology first, then whatever was typed: argparse keeps the last
  # occurrence of a flag, so a command line beats the file it came from.
  ARGS=("${TOPOLOGY_FLAGS[@]}" "${ARGS[@]+"${ARGS[@]}"}")
  ARGS+=(--inventory "$INVENTORY")
fi

if [[ -n "$ADD_COMPONENT" ]]; then
  [[ -z "$ADD_NODE" && -z "$REMOVE_NODE" && -z "$HEALTH_CHECK" ]] \
    || die "--add-component works on its own; run it before or after the others"
  [[ "$CLEANUP" == false ]] || die "--add-component and --cleanup do opposite things; pick one"
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found — deploy one before adding a component to it"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  say ""
  say "${BOLD}Adding $ADD_COMPONENT to cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   PostgreSQL : $FACT_PG"
  say "   Spock      : spock${FACT_SPOCK_MAJOR}"
  say "   Spock nodes: ${FACT_SPOCK:-none}"
  say "   Install    : $FACT_MODE"
  rule
  say ""
  say "${DIM}Installed on every host, then created on every Spock node with its"
  say "own node identity. lolor also joins shared_preload_libraries, which"
  say "PostgreSQL reads only at startup — so those nodes need a restart before"
  say "the extension can be created. Without --restart they are configured and"
  say "the command tells you what is left.${RESET}"
  say ""

  # On a manual-build (source) cluster, each new component is compiled on the
  # hosts, so ask which branch or tag to build it from — the same choice the
  # deploy wizard makes for Spock. A component that already pins a ref with
  # @ref, or one asked for as a package, is left as the caller wrote it. On a
  # packaged cluster there is nothing to build and a ref does not apply, so no
  # question is asked. A blank answer keeps the component's own default (the
  # pgEdge extensions default to the cluster's Spock ref; postgis to the
  # newest 3.6.x tag).
  if [[ "$FACT_MODE" == "source" ]]; then
    REBUILT_COMPONENTS=""
    IFS=',' read -ra _COMPS <<<"$ADD_COMPONENT"
    for _COMP in "${_COMPS[@]}"; do
      _COMP="${_COMP//[[:space:]]/}"
      [[ -n "$_COMP" ]] || continue
      if [[ "$_COMP" == *"@"* || "$_COMP" == *":packages" || "$_COMP" == *":package" ]]; then
        REBUILT_COMPONENTS+="${REBUILT_COMPONENTS:+,}$_COMP"
        continue
      fi
      _NAME="${_COMP%%:*}"
      if [[ "$_NAME" == "postgis" ]]; then
        _REF="$(ask "   Branch or tag to build $_NAME from — 3.6.x only, blank for newest 3.6.x" "")"
      else
        _REF="$(ask "   Branch or tag to build $_NAME from (blank for the default)" "")"
      fi
      if [[ -n "$_REF" ]]; then
        REBUILT_COMPONENTS+="${REBUILT_COMPONENTS:+,}${_NAME}:source@${_REF}"
      else
        REBUILT_COMPONENTS+="${REBUILT_COMPONENTS:+,}$_COMP"
      fi
    done
    ADD_COMPONENT="$REBUILT_COMPONENTS"
    say ""
    say "${DIM}Building: $ADD_COMPONENT${RESET}"
    say ""
  fi

  exec python3 -m deployment.cli add-component \
    --components "$ADD_COMPONENT" \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${COMPONENT_ARGS[@]+"${COMPONENT_ARGS[@]}"}"
fi

if [[ -n "$HEALTH_CHECK" ]]; then
  [[ -z "$ADD_NODE" && -z "$REMOVE_NODE" ]] \
    || die "--health_check tests a deployed cluster; it does not change one. Run it on its own"
  [[ "$CLEANUP" == false ]] || die "--health_check and --cleanup do opposite things; pick one"
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found — deploy one before running its regression suites"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  say ""
  say "${BOLD}Regression suites for cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   PostgreSQL : $FACT_PG"
  say "   Spock      : spock${FACT_SPOCK_MAJOR} (${FACT_BRANCH})"
  say "   Spock nodes: ${FACT_SPOCK:-none}"
  say "   Components : $HEALTH_CHECK"
  [[ -z "$HEALTH_PR" ]] || say "   Change     : $HEALTH_PR"
  rule
  say ""
  if [[ -n "$HEALTH_PR" ]]; then
    say "${DIM}The cluster is taken as deployed from the branch under review; nothing"
    say "is rebuilt. The suites run, then Claude Code on this machine reads the"
    say "change and tries to break it on the running cluster through"
    say "pg_cluster_ctl.sh, leaving the cluster as it found it.${RESET}"
    say ""
  fi
  say "${DIM}Each component's suite is fetched at the ref this cluster was built"
  say "from, into its own directory under /opt/pgedge/regression, and reported"
  say "separately. A suite that cannot run here is skipped with the reason."
  say ""
  say "spock and lolor point pg_regress at a live node, so they test this"
  say "cluster. snowflake's harness does too, through a small symlink shim."
  say "ace starts its own containers: it tests the ACE binary, not this"
  say "cluster — use 'ace table-diff' for that.${RESET}"
  say ""
  if [[ ",$HEALTH_CHECK," == *,failover,* ]]; then
    say "${BOLD}failover stops the leader of a scope that has a standby${RESET}${DIM}, waits"
    say "for Patroni to promote the standby, checks the mesh, and switches the"
    say "scope back. The scope has no leader for the seconds a promotion"
    say "takes.${RESET}"
    say ""
  fi

  exec python3 -m deployment.cli health-check \
    --components "$HEALTH_CHECK" \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${HEALTH_ARGS[@]+"${HEALTH_ARGS[@]}"}"
fi

if [[ -n "$REMOVE_NODE" ]]; then
  [[ -z "$ADD_NODE" ]] || die "--add-node and --remove-node do the opposite of each other; pick one"
  [[ "$CLEANUP" == false ]] || die "--remove-node takes one node out; --cleanup scrubs every host. Pick one"
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found - there is nothing to remove a node from"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  # Which kind of node this is decides what the removal actually does, so say
  # it up front rather than letting the Python side discover it.
  [[ ",$FACT_ALL," == *",$REMOVE_NODE,"* ]] \
    || die "'$REMOVE_NODE' is not a node in cluster '$FACT_CLUSTER'. Nodes: ${FACT_ALL:-none}"
  if [[ ",$FACT_SPOCK," == *",$REMOVE_NODE,"* ]]; then
    REMOVE_KIND="spock"
  else
    REMOVE_KIND="standby"
  fi

  say ""
  say "${BOLD}Removing $REMOVE_KIND node $REMOVE_NODE from cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   Spock nodes: ${FACT_SPOCK:-none}"
  say "   All nodes  : ${FACT_ALL:-none}"
  rule
  say ""

  if [[ "$REMOVE_KIND" == "spock" ]]; then
    SPOCK_COUNT="$(awk -F, '{print NF}' <<<"$FACT_SPOCK")"
    (( SPOCK_COUNT > 1 )) \
      || die "$REMOVE_NODE is the only Spock node in '$FACT_CLUSTER'. Removing it leaves no cluster - use --cleanup to tear the whole thing down"
    say "${DIM}$REMOVE_NODE is un-wired with spock.remove_node from branch"
    say "$FACT_BRANCH: its subscriptions and their replication slots are dropped in"
    say "both directions, then it is deregistered from every peer. Any standby of"
    say "$REMOVE_NODE goes with it. The remaining nodes keep serving throughout.${RESET}"
  else
    say "${DIM}$REMOVE_NODE is a physical replica. Its scope's synchronous"
    say "requirement is lowered first - so its leader never waits for a standby"
    say "that is gone - then Patroni is stopped and the replication slot the"
    say "leader was holding for it is released. No Spock state changes.${RESET}"
  fi
  say ""

  if [[ "$ASSUME_YES" == false ]]; then
    CONFIRM="$(ask "Type '$REMOVE_NODE' to confirm" "")"
    [[ "$CONFIRM" == "$REMOVE_NODE" ]] || die "aborted - nothing was changed"
  fi
  REMOVE_ARGS+=("--yes")

  exec python3 -m deployment.cli node remove "$REMOVE_NODE" \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${REMOVE_ARGS[@]+"${REMOVE_ARGS[@]}"}"
fi

if [[ -n "$ADD_NODE" ]]; then
  [[ "$ADD_NODE" =~ ^[A-Za-z][A-Za-z0-9_]*$ ]] \
    || die "node name '$ADD_NODE' must start with a letter and contain only letters, digits or underscores"
  [[ "$CLEANUP" == false ]] || die "--add-node and --cleanup do the opposite of each other; pick one"
  FACTS="$(cluster_facts "$CLUSTER_NAME")"
  [[ -n "$FACTS" ]] || die "no deployed cluster found — deploy one before adding a node"
  IFS='|' read -r FACT_CLUSTER FACT_PG FACT_SPOCK FACT_ALL FACT_MODE \
    FACT_SPOCK_MAJOR FACT_BRANCH FACT_HA <<<"$FACTS"

  say ""
  say "${BOLD}Adding node $ADD_NODE to cluster '$FACT_CLUSTER'${RESET}"
  rule
  say "   PostgreSQL : $FACT_PG"
  say "   Spock      : spock${FACT_SPOCK_MAJOR}${FACT_MODE:+ ($FACT_MODE)}"
  say "   Spock nodes: ${FACT_SPOCK:-none}"
  say "   All nodes  : ${FACT_ALL:-none}"
  rule
  say ""

  # --- role ----------------------------------------------------------
  if [[ "$FACT_HA" == "none" && "$NODE_ROLE" == "standby" ]]; then
    die "cluster '$FACT_CLUSTER' runs without Patroni, so it cannot take a standby; add a Spock node (--role leader) or redeploy with Patroni"
  fi
  if [[ -z "$NODE_ROLE" && "$FACT_HA" == "none" ]]; then
    say "   ${DIM}This cluster runs without Patroni, so $ADD_NODE will be a Spock node"
    say "   started with pg_ctl; standbys are not available here.${RESET}"
    say ""
    NODE_ROLE="leader"
    NODE_ARGS+=(--role "$NODE_ROLE")
  fi
  if [[ -z "$NODE_ROLE" ]]; then
    say "${BOLD}1) What should $ADD_NODE be?${RESET}"
    say "   1) Spock node  — a multi-master peer, cross-wired to every other node,"
    say "                    leading a Patroni scope of its own"
    say "   2) Standby     — a physical replica of one existing node, which Patroni"
    say "                    can promote if that node fails"
    say ""
    if [[ "$(ask_choice "   Choose 1 or 2" "1" 1 2)" == "2" ]]; then
      NODE_ROLE="standby"
    else
      NODE_ROLE="leader"
    fi
    NODE_ARGS+=(--role "$NODE_ROLE")
    say ""
  fi

  # --- the leader a standby follows -----------------------------------
  if [[ "$NODE_ROLE" == "standby" && -z "$NODE_LEADER" ]]; then
    [[ -n "$FACT_SPOCK" ]] || die "this cluster has no Spock node for a standby to follow"
    say "${BOLD}2) Which node should $ADD_NODE stand by for?${RESET}"
    say "   Spock nodes: $FACT_SPOCK"
    say "   ${DIM}A standby is a copy of one node only; it can never be promoted"
    say "   into a different node's data.${RESET}"
    say ""
    DEFAULT_LEADER="${FACT_SPOCK%%,*}"
    # Bounded, so a closed stdin ends the run instead of spinning on the default.
    for _ in 1 2 3 4 5; do
      NODE_LEADER="$(ask "   Leader node" "$DEFAULT_LEADER")"
      [[ ",$FACT_SPOCK," == *",$NODE_LEADER,"* ]] && break
      warn "'$NODE_LEADER' is not a Spock node in this cluster ($FACT_SPOCK)."
      NODE_LEADER=""
    done
    [[ -n "$NODE_LEADER" ]] || die "no leader chosen for the standby"
    NODE_ARGS+=(--leader "$NODE_LEADER")
    say ""
  fi

  # --- how the leader replicates to it --------------------------------
  # Whether the leader came from a flag or the question above, a standby is
  # the only thing this setting describes.
  if [[ "$NODE_ROLE" == "standby" ]]; then
    if [[ -z "$SYNC_MODE" ]]; then
      say "${BOLD}3) How should $NODE_LEADER replicate to $ADD_NODE?${RESET}"
      ask_sync_mode 1
    fi
    NODE_ARGS+=(--sync-mode "$SYNC_MODE")
    [[ -n "$SYNC_COUNT" ]] && NODE_ARGS+=(--sync-count "$SYNC_COUNT")
    [[ "$SYNC_STRICT" == true ]] && NODE_ARGS+=(--sync-strict)
  elif [[ -n "$SYNC_MODE" || -n "$SYNC_COUNT" || "$SYNC_STRICT" == true ]]; then
    die "--sync-mode, --sync-count and --sync-strict describe how a leader replicates to its standbys; they apply with --role standby"
  fi

  # --- PostgreSQL version ---------------------------------------------
  # A standby is a byte-for-byte copy of its leader, so its version is not a
  # choice; only a Spock node gets asked.
  if [[ "$NODE_ROLE" != "standby" ]]; then
    if [[ -z "$NODE_PG_VERSION" ]]; then
      say "${BOLD}3) Which PostgreSQL version should $ADD_NODE run?${RESET}"
      say "   ${DIM}The cluster runs $FACT_PG. A new node may match it or be newer —"
      say "   an older one cannot replay what its peers produce.${RESET}"
      say ""
      for _ in 1 2 3 4 5; do
        NODE_PG_VERSION="$(ask "   PostgreSQL version" "$FACT_PG")"
        # The minor and the pre-release are independent: 19, 19.0, 19beta3 and
        # 19.0beta3 are all real PostgreSQL versions, and the last is what a
        # cluster on a pre-release actually reports — so an either/or pattern
        # rejects this prompt's own default.
        if [[ ! "$NODE_PG_VERSION" =~ ^[0-9]+(\.[0-9]+)?(beta[0-9]+|rc[0-9]+)?$ ]]; then
          warn "Enter a version like $FACT_PG."
          NODE_PG_VERSION=""
          continue
        fi
        version_at_least "$NODE_PG_VERSION" "$FACT_PG" && break
        [[ $? -eq 2 ]] && break   # comparison unavailable; the deployment checks it
        warn "PostgreSQL $NODE_PG_VERSION is older than the cluster's $FACT_PG — enter $FACT_PG or newer."
        NODE_PG_VERSION=""
      done
      [[ -n "$NODE_PG_VERSION" ]] || die "no usable PostgreSQL version given"
      say ""
    else
      version_at_least "$NODE_PG_VERSION" "$FACT_PG" || [[ $? -eq 2 ]] \
        || die "PostgreSQL $NODE_PG_VERSION is older than the cluster's $FACT_PG; a new node must match it or be newer"
    fi
    # Appended here, not at the prompt: --pg-version may also have arrived as a
    # flag, which the deploy parser captured.
    NODE_ARGS+=(--pg-version "$NODE_PG_VERSION")
  elif [[ -n "$NODE_PG_VERSION" ]]; then
    die "--pg-version does not apply to a standby: it runs the same version as its leader"
  fi

  # --- Spock version and branch ---------------------------------------
  # A standby copies its leader byte for byte, so it runs the leader's Spock.
  if [[ "$NODE_ROLE" != "standby" ]]; then
    if [[ -z "$NODE_SPOCK_MAJOR" ]]; then
      say "${BOLD}4) Which Spock version should $ADD_NODE run?${RESET}"
      say "   ${DIM}The cluster runs spock${FACT_SPOCK_MAJOR}. A newer Spock on the new node is"
      say "   supported — it can read an older peer's stream, not the reverse —"
      say "   so this may match the cluster or be newer, never older.${RESET}"
      say ""
      NODE_SPOCK_MAJOR="$(ask_choice "   Spock major version (50 or 60)" "$FACT_SPOCK_MAJOR" 50 60)"
      say ""
    fi
    if (( NODE_SPOCK_MAJOR < FACT_SPOCK_MAJOR )); then
      die "the cluster runs spock$FACT_SPOCK_MAJOR; a new node may not run an older Spock than its peers. Use spock$FACT_SPOCK_MAJOR or later"
    fi
    if [[ "$NODE_SPOCK_MAJOR" != "$FACT_SPOCK_MAJOR" ]]; then
      say "   ${DIM}Mixed-version add: the cluster moves from spock$FACT_SPOCK_MAJOR to spock$NODE_SPOCK_MAJOR one node"
      say "   at a time. Every existing node needs Spock 5.0.9 or later.${RESET}"
      say ""
    fi
    NODE_ARGS+=(--spock-major "$NODE_SPOCK_MAJOR")

    if [[ "$FACT_MODE" == "source" ]]; then
      if [[ -z "$NODE_SPOCK_BRANCH" ]]; then
        say "${BOLD}5) Which Spock branch should $ADD_NODE build from?${RESET}"
        say "   ${DIM}This cluster is built from source, so Spock is compiled from a"
        say "   git branch or tag of github.com/pgEdge/spock.${RESET}"
        say ""
        # The cluster's branch is the right default only while the major
        # matches; otherwise take that major's own branch.
        if [[ "$NODE_SPOCK_MAJOR" == "$FACT_SPOCK_MAJOR" && -n "$FACT_BRANCH" ]]; then
          BRANCH_DEFAULT="$FACT_BRANCH"
        else
          BRANCH_DEFAULT="$(default_spock_branch "$NODE_SPOCK_MAJOR")"
        fi
        NODE_SPOCK_BRANCH="$(ask "   Spock branch or tag" "$BRANCH_DEFAULT")"
        say ""
      fi

      # Spock is built into the PostgreSQL prefix. A different branch on the
      # cluster's own major would rebuild it under the running nodes, which the
      # deployment refuses — so say that here, while it is still a choice.
      if [[ -n "$NODE_SPOCK_BRANCH" && "$NODE_SPOCK_BRANCH" != "$FACT_BRANCH" ]] \
         && [[ "$(pg_major_of "${NODE_PG_VERSION:-$FACT_PG}")" == "$(pg_major_of "$FACT_PG")" ]]; then
        warn "branch $NODE_SPOCK_BRANCH differs from the cluster's $FACT_BRANCH, and $ADD_NODE would share the PostgreSQL prefix the running nodes use."
        say "   ${DIM}Spock lives inside that prefix, so building it there would replace"
        say "   the Spock those nodes are running. Either keep $FACT_BRANCH, or give"
        say "   $ADD_NODE its own prefix by choosing a different PostgreSQL version.${RESET}"
        say ""
      fi
      NODE_ARGS+=(--spock-branch "$NODE_SPOCK_BRANCH")
    elif [[ -n "$NODE_SPOCK_BRANCH" ]]; then
      die "--spock-branch applies to a source-built cluster; this one installs packages"
    fi
  elif [[ -n "$NODE_SPOCK_MAJOR" || -n "$NODE_SPOCK_BRANCH" ]]; then
    die "--spock-major and --spock-branch do not apply to a standby: it runs exactly what its leader runs"
  fi

  say "${DIM}The node is prepared, then bootstrapped and joined to the cluster."
  say "Existing nodes stay up throughout.${RESET}"
  say ""
  exec python3 -m deployment.cli node add --name "$ADD_NODE" \
    --inventory "$INVENTORY" \
    ${CLUSTER_NAME:+--cluster "$CLUSTER_NAME"} \
    "${NODE_ARGS[@]+"${NODE_ARGS[@]}"}"
fi

if [[ "$CLEANUP" == true ]]; then
  say ""
  say "${BOLD}Host cleanup${RESET}"
  rule
  say "Hosts in $(basename "$INVENTORY") ($(host_count)):"
  show_hosts
  rule
  say ""
  exec python3 -m deployment.cli cleanup --inventory "$INVENTORY" \
    "${CLEANUP_ARGS[@]+"${CLEANUP_ARGS[@]}"}"
fi

# ---------------------------------------------------------------------------
# Interactive prompts
# ---------------------------------------------------------------------------

if [[ "$INTERACTIVE" == true ]]; then
  say ""
  say "${BOLD}PostgreSQL cluster deployment — Patroni + Spock${RESET}"
  rule
  say ""

  # --- 1. hosts ------------------------------------------------------
  say "${BOLD}1) Which machines should the cluster run on?${RESET}"
  HOSTS="$( [[ -f "$INVENTORY" ]] && host_count || echo 0 )"
  if (( HOSTS > 0 )); then
    say "   $(basename "$INVENTORY") currently lists $HOSTS host(s):"
    show_hosts
    say ""
    say "   1) Use these hosts"
    say "   2) Enter host details now (rewrites $(basename "$INVENTORY"))"
    say "   3) This machine only — localhost, no SSH"
    say ""
    HOST_CHOICE="$(ask_choice "   Choose 1, 2 or 3" "1" 1 2 3)"
  else
    say "   ${DIM}No inventory yet, so the hosts have to be entered here.${RESET}"
    say ""
    say "   2) Enter host details now"
    say "   3) This machine only — localhost, no SSH"
    say ""
    HOST_CHOICE="$(ask_choice "   Choose 2 or 3" "2" 2 3)"
  fi

  if [[ "$HOST_CHOICE" == "3" ]]; then
    write_inventory "local|localhost|$(id -un)|22||yes"
    say "   ${GREEN}Everything will run on this machine; nodes are separated by port.${RESET}"
  elif [[ "$HOST_CHOICE" == "2" ]]; then
    say ""
    say "   ${DIM}Each machine needs an address reachable over SSH and a user"
    say "   with passwordless sudo. Enter localhost for this machine.${RESET}"
    MACHINES="$(ask_int "   How many machines" "2" 1 32)"
    HOST_SPECS=()
    for ((m = 1; m <= MACHINES; m++)); do
      say ""
      say "   ${BOLD}Machine $m${RESET}"
      HOST_ADDR=""
      while [[ -z "$HOST_ADDR" ]]; do
        HOST_ADDR="$(ask "     Hostname or IP" "")"
        [[ -n "$HOST_ADDR" ]] || warn "An address is required."
      done
      HOST_IS_LOCAL=no
      case "$HOST_ADDR" in
        localhost|127.0.0.1|::1) HOST_IS_LOCAL=yes ;;
      esac
      if [[ "$HOST_IS_LOCAL" == yes ]]; then
        HOST_USER="$(ask "     User to run as" "$(id -un)")"
        HOST_SSH_PORT=22
        HOST_KEY=""
        say "     ${DIM}localhost — commands run directly, no SSH.${RESET}"
      else
        HOST_USER="$(ask "     SSH username" "root")"
        HOST_SSH_PORT="$(ask_int "     SSH port" "22" 1 65535)"
        HOST_KEY="$(ask "     SSH private key file (empty to use your ssh-agent)" "")"
      fi
      HOST_NAME="$(ask "     Name for this machine" "$HOST_ADDR")"
      HOST_SPECS+=("$HOST_NAME|$HOST_ADDR|$HOST_USER|$HOST_SSH_PORT|$HOST_KEY|$HOST_IS_LOCAL")
    done
    write_inventory "${HOST_SPECS[@]}"
    say ""
    say "   ${GREEN}Saved to $INVENTORY${RESET}"
  fi

  check_inventory
  HOSTS="$(host_count)"
  [[ "$HOSTS" -gt 0 ]] || die "no enabled hosts in $INVENTORY"
  MACHINE_COUNT="$(distinct_machine_count)"
  if (( MACHINE_COUNT < HOSTS )); then
    warn "$HOSTS host entries resolve to $MACHINE_COUNT machine(s); the nodes"
    warn "sharing a machine get separate ports, but no host-failure protection."
  fi
  say ""

  # --- 2. deployment method ------------------------------------------
  say "${BOLD}2) How should PostgreSQL and Spock be installed?${RESET}"
  say "   1) Native packages  — install from the pgEdge repository (fast, recommended)"
  say "   2) Manual build     — build PostgreSQL and Spock from source (slow, ~20-40 min/host)"
  say ""
  METHOD="$(ask_choice "   Choose 1 or 2" "1" 1 2)"
  if [[ "$METHOD" == "2" ]]; then
    MODE="source"
  else
    MODE="packages"
  fi
  say ""

  # --- 3. node count -------------------------------------------------
  say "${BOLD}3) How many Spock nodes should the cluster have?${RESET}"
  say "   Every node is a multi-master peer, cross-wired to all the others."
  if (( MACHINE_COUNT == 1 )); then
    say "   ${DIM}One machine is available, so every node shares it on separate"
    say "   ports (5432, 5433, ...) — fine for testing, not for HA.${RESET}"
  else
    say "   ${DIM}$MACHINE_COUNT machines available: the first $MACHINE_COUNT nodes each get"
    say "   their own; any beyond that share a machine on separate ports.${RESET}"
  fi
  say ""
  NODES="$(ask_int "   Number of nodes" "2" 1 32)"
  say ""

  # --- 4. PostgreSQL version -----------------------------------------
  say "${BOLD}4) Which PostgreSQL version?${RESET}"
  PG_MAJOR="$(ask_choice "   Major version (16, 17, 18 or 19)" "17" 16 17 18 19)"
  PG_VERSION=""
  if [[ "$MODE" == "source" ]]; then
    say "   ${DIM}A source build downloads an exact release tarball.${RESET}"
    # Ask the mirror rather than guess: a major that has not reached release
    # has only betas, so an invented ${PG_MAJOR}.0 is a 404 half an hour in.
    PUBLISHED="$(published_pg_versions "$PG_MAJOR")"
    NEWEST="$(printf '%s' "$PUBLISHED" | tail -n 1)"
    if [[ -n "$PUBLISHED" ]]; then
      say "   ${DIM}Published for $PG_MAJOR: $(printf '%s' "$PUBLISHED" | tr '\n' ' ')${RESET}"
    fi
    say ""
    for _ in 1 2 3 4 5; do
      PG_VERSION="$(ask "   Exact version to build" "${NEWEST:-}")"
      # Anchored, and a bare major is still refused: a source build needs an
      # exact version to fetch. 19.0beta3 has to pass, though.
      if [[ ! "$PG_VERSION" =~ ^${PG_MAJOR}(\.[0-9]+(beta[0-9]+|rc[0-9]+)?|beta[0-9]+|rc[0-9]+)$ ]]; then
        warn "That does not look like a $PG_MAJOR release (expected ${PG_MAJOR}.x, ${PG_MAJOR}betaN or ${PG_MAJOR}rcN)."
        PG_VERSION=""
        continue
      fi
      if [[ -n "$PUBLISHED" ]] && ! printf '%s\n' "$PUBLISHED" | grep -qx "$PG_VERSION"; then
        warn "PostgreSQL $PG_VERSION is not published; the newest for $PG_MAJOR is $NEWEST."
        PG_VERSION=""
        continue
      fi
      break
    done
    [[ -n "$PG_VERSION" ]] || die "no published PostgreSQL version chosen for $PG_MAJOR"
  fi
  say ""

  # --- 5. high availability ------------------------------------------
  # Patroni is the default: it runs every instance, restarts one that dies
  # and can promote a standby. Saying no gives plain PostgreSQL servers
  # started with pg_ctl -- fine for a test mesh, with nothing underneath it.
  say "${BOLD}5) Should Patroni manage the nodes?${RESET}"
  say "   Patroni runs each PostgreSQL instance, keeps it up, and can promote a"
  say "   standby when a node fails. It needs etcd on the hosts."
  say "   ${DIM}Without it every node is a plain server started with pg_ctl: no"
  say "   standbys, no automatic failover, and a node that stops stays stopped"
  say "   until 'service start' is run.${RESET}"
  say ""
  WANT_PATRONI="$(ask_choice "   Use Patroni for high availability? (y/n)" "y" y n)"
  say ""

  # --- 6. standbys ---------------------------------------------------
  # Standbys are off by default: they double the instance count and are only
  # worth their cost when a node has to survive its own failure. The list is
  # asked for only after someone says they want one -- and only with Patroni,
  # which is what clones, streams to and promotes one.
  NODE_LIST=""
  for ((i = 1; i <= NODES; i++)); do
    NODE_LIST="${NODE_LIST}${NODE_LIST:+, }n$i"
  done
  STANDBY=""
  WANT_STANDBY="n"
  if [[ "$WANT_PATRONI" == "y" ]]; then
    say "${BOLD}6) Should any node get a Patroni standby?${RESET}"
    say "   A standby is a physical replica Patroni can promote if its node fails."
    say "   ${DIM}Optional — without one, a failed node stays down until you fix it,"
    say "   and the other Spock nodes keep serving writes.${RESET}"
    say ""
    WANT_STANDBY="$(ask_choice "   Add standbys? (y/n)" "n" y n)"
  else
    say "${BOLD}6) Standbys${RESET} ${DIM}— not available without Patroni; skipped${RESET}"
  fi
  if [[ "$WANT_STANDBY" == "y" ]]; then
    say ""
    say "   Nodes in this cluster: $NODE_LIST"
    say "   ${DIM}Comma-separated, or 'all' for every node.${RESET}"
    while [[ -z "$STANDBY" ]]; do
      STANDBY="$(ask "   Standby for which node(s)" "n1")"
      if [[ "$STANDBY" == "all" ]]; then
        STANDBY="$(printf '%s' "$NODE_LIST" | tr -d ' ')"
      fi
      for entry in ${STANDBY//,/ }; do
        if [[ ! "$entry" =~ ^n[0-9]+$ ]] || (( ${entry#n} < 1 || ${entry#n} > NODES )); then
          warn "Unknown node '$entry' — this cluster has $NODE_LIST."
          STANDBY=""
          break
        fi
      done
    done
  fi

  if [[ -n "$STANDBY" ]]; then
    say ""
    STANDBY_COUNT=$(printf '%s' "$STANDBY" | tr ',' '\n' | grep -c .)
    ask_sync_mode "$STANDBY_COUNT"
  fi
  say ""

  # --- 7. remaining options ------------------------------------------
  say "${BOLD}7) Anything else${RESET} ${DIM}(press Enter to accept each default)${RESET}"
  CLUSTER="$(ask "   Cluster name" "pgedge")"
  SPOCK_MAJOR="$(ask_choice "   Spock major version (50 or 60)" "50" 50 60)"
  if [[ "$MODE" == "packages" ]]; then
    CHANNEL="$(ask_choice "   Repository channel (release, staging, daily)" "release" release staging daily)"
    SPOCK_BRANCH=""
  else
    CHANNEL=""
    SPOCK_BRANCH="$(ask "   Spock git branch to build" "$(default_spock_branch "$SPOCK_MAJOR")")"
  fi
  DB_NAME="$(ask "   Database name" "postgres")"
  DB_USER="$(ask "   Database superuser" "postgres")"

  # Instances sharing a machine are told apart by port, so it is worth being
  # able to move the first one clear of an existing PostgreSQL.
  BASE_PORT=""
  BASE_RESTAPI_PORT=""
  INSTANCES="$NODES"
  if [[ -n "$STANDBY" ]]; then
    IFS=',' read -r -a STANDBY_LIST <<<"$STANDBY"
    INSTANCES=$(( NODES + ${#STANDBY_LIST[@]} ))
  fi
  if (( INSTANCES > MACHINE_COUNT )); then
    say "   ${DIM}Several instances share a machine; each one takes the next"
    if [[ "$WANT_PATRONI" == "y" ]]; then
      say "   port up from these (5432, 5433, ... and 8008, 8009, ...).${RESET}"
    else
      say "   port up from this (5432, 5433, ...).${RESET}"
    fi
    BASE_PORT="$(ask_int "   First PostgreSQL port on each machine" "5432" 1024 65000)"
    if [[ "$WANT_PATRONI" == "y" ]]; then
      BASE_RESTAPI_PORT="$(ask_int "   First Patroni REST port on each machine" "8008" 1024 65000)"
    fi
  fi
  CLEAN="$(ask_choice "   Wipe any previous deployment on these hosts first? (y/n)" "n" y n)"
  say ""

  # --- 8. optional add-ons --------------------------------------------
  say "${BOLD}8) Any optional add-ons?${RESET}"
  say "   ${DIM}lolor      stores large objects in its own schema instead of the"
  say "              catalog, so Spock can replicate them"
  say "   snowflake  int8 sequences that embed a node id, so multi-master nodes"
  say "              cannot generate colliding keys"
  say "   ace        the Active Consistency Engine: a command-line tool that"
  say "              compares nodes and repairs differences. Not an in-database"
  say "              extension, and independent of the PostgreSQL version"
  say "   postgis    upstream spatial types and functions, pinned to the 3.6"
  say "              series (the newest 3.6.x tag when built from source)"
  say "   All are optional and off by default.${RESET}"
  say ""
  PG_EXTENSIONS=""
  for EXT in lolor snowflake ace postgis; do
    # postgis is upstream, not a pgEdge package, so it is named plainly.
    if [[ "$EXT" == "postgis" ]]; then EXT_LABEL="postgis"; else EXT_LABEL="pgedge-$EXT"; fi
    WANT="$(ask_choice "   Install $EXT_LABEL? (y/n)" "n" y n)"
    [[ "$WANT" == "y" ]] || continue
    # The same choice the cluster itself was given, defaulting to it: a
    # source-built cluster has no package repository to install from.
    EXT_MODE="$(ask_choice "     Install $EXT from packages or build from source?" \
                           "$MODE" packages source)"
    EXT_ENTRY="$EXT_LABEL:$EXT_MODE"
    if [[ "$EXT_MODE" == "packages" ]]; then
      if [[ "$EXT" == "postgis" ]]; then
        say "     ${DIM}from the OS / PGDG packages (the 3.6 series package).${RESET}"
      else
        # The channel was settled a moment ago, and it is the channel this
        # package comes from too — say so rather than leaving it implied.
        say "     ${DIM}from the ${CHANNEL:-release} channel, like the server itself.${RESET}"
      fi
    fi
    if [[ "$EXT_MODE" == "source" ]]; then
      if [[ "$EXT" == "ace" ]]; then
        say "     ${DIM}ace is written in Go; the toolchain is installed if the host has none.${RESET}"
      elif [[ "$EXT" == "postgis" ]]; then
        # Pinned to 3.6: the newest in-series tag is resolved automatically, and
        # GEOS/PROJ/GDAL dev packages are installed before the build.
        say "     ${DIM}builds the newest 3.6.x tag; GEOS/PROJ/GDAL dev packages are installed first.${RESET}"
      fi
      # postgis chooses its own tag from the 3.6 series; everything else asks.
      if [[ "$EXT" != "postgis" ]]; then
        EXT_REF="$(ask "     Which $EXT branch or tag should be built?" "main")"
        EXT_ENTRY="$EXT_ENTRY@$EXT_REF"
      fi
    fi
    PG_EXTENSIONS="${PG_EXTENSIONS:+$PG_EXTENSIONS,}$EXT_ENTRY"
  done
  if [[ -z "$PG_EXTENSIONS" ]]; then
    PG_EXTENSIONS="none"
    say "   ${DIM}No optional extensions.${RESET}"
  fi
  say ""

  # --- assemble ------------------------------------------------------
  # PLAN_ARGS holds only the flags the `plan` subcommand accepts; ARGS adds the
  # ones that are meaningful only to an actual deployment.
  PLAN_ARGS=(--mode "$MODE" --nodes "$NODES" --pg-major "$PG_MAJOR"
             --cluster "$CLUSTER" --spock-major "$SPOCK_MAJOR"
             --db-name "$DB_NAME" --db-user "$DB_USER"
             --inventory "$INVENTORY")
  [[ -n "$PG_VERSION" ]] && PLAN_ARGS+=(--pg-version "$PG_VERSION")
  [[ "$WANT_PATRONI" == "n" ]] && PLAN_ARGS+=(--no-patroni)
  [[ -n "$STANDBY" ]]    && PLAN_ARGS+=(--standby "$STANDBY")
  [[ -n "$CHANNEL" ]]    && PLAN_ARGS+=(--channel "$CHANNEL")
  [[ -n "$PG_EXTENSIONS" ]] && PLAN_ARGS+=(--pg-extensions "$PG_EXTENSIONS")
  [[ -n "$BASE_PORT" ]]  && PLAN_ARGS+=(--base-port "$BASE_PORT")
  [[ -n "$BASE_RESTAPI_PORT" ]] && PLAN_ARGS+=(--base-restapi-port "$BASE_RESTAPI_PORT")
  [[ -n "$SYNC_MODE" ]]  && PLAN_ARGS+=(--sync-mode "$SYNC_MODE")
  [[ -n "$SYNC_COUNT" ]] && PLAN_ARGS+=(--sync-count "$SYNC_COUNT")
  [[ "$SYNC_STRICT" == true ]] && PLAN_ARGS+=(--sync-strict)

  ARGS=("${PLAN_ARGS[@]}")
  [[ -n "$SPOCK_BRANCH" ]] && ARGS+=(--spock-branch "$SPOCK_BRANCH")
  [[ "$CLEAN" == "y" ]]    && ARGS+=(--clean)

  # --- confirm -------------------------------------------------------
  rule
  say "${BOLD}Planned deployment${RESET}"
  rule
  if ! python3 -m deployment.cli plan "${PLAN_ARGS[@]}"; then
    die "the requested topology is not valid — nothing was changed"
  fi
  rule
  say ""
  if [[ "$MODE" == "source" ]]; then
    say "${YELLOW}A source build compiles PostgreSQL on every host; expect 20-40 minutes each.${RESET}"
  fi
  PROCEED="$(ask_choice "Start the deployment? (yes/no)" "yes" yes no)"
  if [[ "$PROCEED" != "yes" ]]; then
    say "Cancelled — nothing was changed."
    exit 0
  fi
  # Asked and answered here, so the deploy command must not ask again.
  ASSUME_YES=true
  say ""
fi

# A flag-driven run never reached the prompt above, so the deploy command asks
# once the summary is on screen — unless there is nobody at a terminal to ask.
[[ "$ASSUME_YES" == true ]] && ARGS+=(--yes)

# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

exec python3 -m deployment.cli deploy "${ARGS[@]}"
