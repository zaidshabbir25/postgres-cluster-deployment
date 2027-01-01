# postgres-cluster-deployment by Zaid

Deploy an **n-node PostgreSQL cluster** with [Spock](https://github.com/pgEdge/spock)
multi-master replication and [Patroni](https://patroni.readthedocs.io/) high
availability, onto machines you already have, over SSH.

Answer five questions and you get a cross-wired multi-master cluster with
per-node failover, passwordless `psql` access everywhere, an HTML report of
exactly what happened, and a live health dashboard.

```console
$ ./pg_deploy_cluster.sh
1) Which machines should the cluster run on?
2) How should PostgreSQL and Spock be installed?
3) How many Spock nodes should the cluster have?
4) Which PostgreSQL version?
5) Should any node get a Patroni standby?   (default: no)
```

The first question writes `configuration/inventory.json` for you, so there is
nothing to edit by hand before the first run.

---

## What it builds

Two different replication layers do two different jobs, and keeping them
straight is the key to understanding this tool.

**Spock** gives you *multi-master*: every Spock node accepts writes and
replicates logically to every other Spock node, in both directions. Nodes are
cross-wired into a full mesh.

**Patroni** gives you *high availability within one node*: each Spock node is
the leader of its own Patroni scope, and its standbys are physical replicas of
that node alone. If `n1` dies, Patroni promotes `n1s1` — it never promotes `n2`,
because `n2` is a peer holding different data, not a copy.

```
                Spock multi-master mesh — logical, bidirectional
        ┌───────────────────────────────────────────────────────────┐
        │                                                           │
   ┌────▼───┐                  ┌────────┐                   ┌───────▼┐
   │   n1   │◀────────────────▶│   n2   │◀─────────────────▶│   n3   │
   └────┬───┘                  └────┬───┘                   └────────┘
        │ streaming replication     │ streaming replication
   ┌────▼───┐                  ┌────▼───┐
   │  n1s1  │                  │  n2s1  │
   └────────┘                  └────────┘

   scope demo-n1               scope demo-n2               scope demo-n3
   (leader + standby)          (leader + standby)          (leader only)
```

Every Spock node is its own scope, so a failover is always contained: it changes
which machine serves `n1`, never which data `n1` holds.

The Patroni layer is optional. Answer no to the deploy script's question
about it, or pass `--no-patroni`, and every node is a plain PostgreSQL server
that the tool initialises and starts with `pg_ctl`: the same Spock mesh on
top, with no etcd underneath, no standbys, no switchover, and nothing that
restarts a node which stops. See [Without Patroni](#without-patroni).

### Placement

One Spock node per host. If you ask for more nodes than you have hosts, the
surplus is packed onto the least-loaded hosts on separate ports (5432, 5433, …)
— useful for a single-VM test cluster, and reported as a shared failure domain
so nobody mistakes it for HA. A standby is always placed on a *different* host
from its leader when one is free; when it cannot be, the plan says so.

`etcd` (the store Patroni elects leaders through) is sized from the host count:
three or more hosts get a 3-member cluster that survives losing a machine, fewer
get a single member that is flagged as a single point of failure.

---

## Requirements

**Control machine** (where you run these scripts) — Python 3.9+ and network
reach to your hosts. `./pg_deploy_cluster.sh` creates a virtualenv and installs
`paramiko`, `PyYAML` and `Flask` on first run.

**Target hosts** — a RHEL-family (RHEL, Rocky, AlmaLinux, Oracle Linux) or
Debian-family (Debian, Ubuntu) machine, reachable over SSH, with a login user
that has **passwordless sudo**. Every step runs through `sudo -n`.

Hosts must reach each other on the PostgreSQL ports (5432+), the Patroni REST
ports (8008+) and etcd's ports (2379/2380). On AWS that means a security group
allowing those ports between the instances.

---

## Quick start

```bash
git clone <this repo> && cd postgres-cluster-deployment

# 1. Deploy. Asks for your machines, then the topology, then shows the plan
#    and waits for confirmation.
./pg_deploy_cluster.sh

# ...or describe the machines up front and skip that question.
cp configuration/inventory.example.json configuration/inventory.json
$EDITOR configuration/inventory.json

# 2. Watch it.
./pg_cluster_status.sh
./pg_dashboard.sh          # http://127.0.0.1:8080
```

### The inventory

The inventory lists **hosts only** — how many nodes land on them is decided per
deployment. That separation is what lets one inventory serve a 2-node and a
6-node cluster.

```json
{
  "defaults": { "cluster_name": "pgedge", "pg_major": "17", "spock_major": "50" },
  "hosts": [
    { "name": "node-a", "host": "10.0.1.11", "username": "rocky",  "enabled": true },
    { "name": "node-b", "host": "10.0.1.12", "username": "rocky",  "enabled": true },
    { "name": "node-c", "host": "10.0.1.13", "username": "ubuntu", "enabled": false }
  ]
}
```

`defaults` supplies fallbacks for anything you do not pass on the command line.
Set `"enabled": false` to park a host without deleting it.

The interactive run's first question offers to write this file: keep the hosts
already listed, type in new ones (address, SSH user, SSH port, key file), or
pick "this machine only" for a localhost cluster with no SSH. The previous file
is kept as `inventory.json.bak`, and the `defaults` block is carried over.

List each machine **once**. A machine carrying several instances separates them
by port — `5432, 5433, ...` for PostgreSQL and `8008, 8009, ...` for the Patroni
REST API — and that counting is per machine, not per inventory entry, so two
entries pointing at the same address do not collide on 5432. When the run
detects instances sharing a machine it also asks which ports to start from, in
case something already owns 5432.

**SSH keys.** Leave `key_file` empty and `ssh-add` your key — that is the
default and nothing sensitive touches the repo. Otherwise set
`PG_CLUSTER_SSH_KEY`, or put a key in `keys/` (gitignored) and `chmod 600` it.
`configuration/inventory.json` is gitignored too, because it names your
machines.

The key path is kept in the cluster's saved state, because that is how a later
`--add-node`, `--add-component` or `--health_check` reaches the hosts again. It
is left out of the HTML reports, which get shared around. A cluster whose state
was written before this reads the path back from the inventory on load, so it
stays reachable without a redeploy.

**A key with a passphrase** is handled three ways, in this order:

| | |
|---|---|
| `PG_CLUSTER_SSH_PASSPHRASE` | for an unattended run |
| a prompt | asked once per key, not once per host, and only when there is a terminal to ask at |
| the ssh agent | what an encrypted key falls back to, since a key with a passphrase is usually loaded into one already |

Pressing Enter at the prompt chooses the agent. A scripted run is never
prompted — a question with nobody to answer it would hang the deployment — so
it goes straight to the agent.

If none of those unlock it, the run stops immediately rather than retrying: the
key will be just as encrypted on the third attempt, and the message names
`ssh-add`, `PG_CLUSTER_SSH_PASSPHRASE` and `PG_CLUSTER_SSH_KEY` rather than
repeating `Private key file is encrypted` three times.

### Named topologies

The wizard asks a dozen questions and most of the answers are the same every
time. `configuration/topologies.json` holds them under a name, so a shape that
has been agreed once is deployed again without anyone retyping it — and
reviewed as a diff rather than recalled from a terminal transcript.

```bash
./pg_deploy_cluster.sh --list-topologies
./pg_deploy_cluster.sh --topology 3-node
./pg_deploy_cluster.sh --topology 3-node --pg-major 18    # that shape, on 18
```

Seven ship:

| Topology | Machines | Nodes | Standbys | Components | Install |
|---|---|---|---|---|---|
| `2-node` | inventory | 2 | — | — | packages |
| `3-node` | inventory | 3 | — | — | packages |
| `2-node-ha` | inventory | 2 | n1, n2 (sync) | — | packages |
| `2-node-extensions` | inventory | 2 | — | all three | packages |
| `3-node-extensions` | inventory | 3 | — | all three | packages |
| `3-node-extensions-source` | inventory | 3 | — | all three | source |
| `local-sandbox` | this machine | 3 | — | all three | packages |

`3-node` is the smallest shape that also gives etcd a quorum surviving the loss
of a machine. The `-extensions` shapes are the ones to deploy when the cluster
will be checked with `--health_check lolor,snowflake,ace`, since those suites
need their components present. `local-sandbox` runs every node on one machine,
separated by port — no SSH and no HA, but a real mesh to develop against.

Each definition is written in the **five groups the wizard asks its questions
in**, because twenty keys in one block give no clue which of them belong
together:

```jsonc
{
  "hosts":        { "host_source": "inventory" },
  "install":      { "deploy_mode": "packages", "repo_channel": "release",
                    "pg_major": "17", "spock_major": "50" },
  "cluster":      { "node_count": 3, "cluster_name": "pgedge" },
  "components":   { "lolor": { "install": "packages" },
                    "snowflake": { "install": "source", "ref": "v2.0" },
                    "ace": { "install": "none" } },
  "availability": { "standby_of": ["n1"], "synchronous_mode": "on" }
}
```

The groups are presentation only — they are flattened on the way in, so a key
is spelled the same here, in `inventory.json`'s `defaults` and in
`ClusterPlan`, rather than a third spelling of `node_count`. A key written in
the wrong group is refused by name, with the right one; otherwise the grouping
would be decorative. Every key and every group is optional, and a definition
written flat still loads.

A topology describes the **shape, not the machines**: `hosts` picks a host
list, it does not contain one, so the same topology deploys to staging and to
production without editing it. `host_source: "inventory"` uses the hosts
already listed; `"localhost"` deploys to this machine alone, writing
`configuration/inventory.local.json` rather than touching your real inventory;
`inventory_file` points at a different host list. A `--inventory` that was
actually typed still wins over any of them.

`components` says how each one arrives: `packages`, `source` (with an optional
`ref` naming the branch or tag), or `none`. A packaged component comes from the
same `repo_channel` as the server. Selecting lolor costs one restart of every
server during setup, because it has to be in `shared_preload_libraries`;
snowflake and ACE do not. A cluster deployed without a component can gain one
later with `--add-component`, so the topology is the starting shape rather than
a limit. The packed `--pg-extensions` string is still accepted, as
`components.pg_extensions`, but the two forms cannot be mixed in one topology.

Add your own by copying an entry; `_field_notes` documents every key under its
group, including what each component requires.

Precedence runs command line → topology → inventory defaults → built-in
defaults, which is why `--topology 3-node --pg-major 18` is that shape on
PostgreSQL 18.

A topology is validated when it is **read**, not when the deployment reaches
the part that would break: a source build with no exact `pg_version`, a
`standby_of` naming a node a cluster that size will never have, a misspelled
key that would otherwise be silently ignored, a key filed under the wrong
group, and an unusable component list are all refused up front, with the
reason.

### Rehearse without touching anything

```bash
./pg_deploy_cluster.sh --dry-run --nodes 3 --standby n1,n2
./pg_deploy_cluster.sh --dry-run --topology 3-node
```

```
NODE       ROLE      HOST             ADDRESS          PG      API    SCOPE       FOLLOWS
n1         spock     node-a           10.0.1.11        5432    8008   demo-n1     -
n2         spock     node-b           10.0.1.12        5432    8008   demo-n2     -
n3         spock     node-c           10.0.1.13        5432    8008   demo-n3     -
n1s1       standby   node-b           10.0.1.12        5433    8009   demo-n1     n1
n2s1       standby   node-a           10.0.1.11        5433    8009   demo-n2     n2

Standby placement:
  n1s1 follows n1: node-b vs leader on node-a — survives host loss
  n2s1 follows n2: node-a vs leader on node-b — survives host loss
```

---

## Project layout

```
pg_deploy_cluster.sh      Interactive entry point — asks the four questions
pg_cluster_ctl.sh         Operate a deployed cluster (node/spock/db/service/...)
pg_cluster_status.sh      Cluster health in the terminal; exits non-zero if unhealthy
pg_dashboard.sh           Starts the live web dashboard

aspects/                  Reusable building blocks. Each module owns one concern
                          and takes an executor as its first argument, so the same
                          code drives one VM or twenty.
  ssh_executor.py           Every remote command goes through here
  platform_detect.py        RHEL vs Debian: package names, paths, toolchain
  prereq_setup.py           Base tools, apt-lock handling, PGDG muted
  configure_repository.py   pgEdge repo: release / staging / daily
  package_management.py     Install, query, version-normalise, remove
  source_build.py           Build PostgreSQL + Spock from source
  pg_server_management.py   Cluster lifecycle, psql, GUC version gating
  auth_setup.py             .pgpass, pg_service.conf, pg_hba — passwordless psql
  etcd_management.py        The DCS Patroni elects through
  patroni_management.py     Config rendering, startup, scope inspection
  spock_management.py       Deployment-time Spock: extensions, zodan, cross-wiring
  spock_operations.py       Day-two Spock: repsets, subscriptions, DDL, sequences
  db_operations.py          Databases, GUCs, read-only mode, fio
  cluster_services.py       Patroni / PostgreSQL / etcd control per node
  app_management.py         pgbench and sample workloads for exercising a cluster
  consistency.py            Cross-node diffing: spock, repset, schema, table data
  service_management.py     systemd, degrading gracefully where it is absent
  cluster_model.py          Host / Node / ClusterPlan — the shared data model
  inventory.py              Loads and validates the inventory and version pins
  state.py                  Persisted record of what has been deployed
  health.py                 Collects one full cluster health snapshot
  logging_setup.py          Run-scoped logs and the step timeline

deployment/               Orchestration: what to do, in what order
  topology.py               Inventory + node count -> concrete layout
  deploy_cluster.py         The end-to-end deployment
  add_node.py               Add a Spock node (multi-master peer) to a live cluster
  remove_node.py            Remove a Spock node, detaching it in both directions
  add_standby.py            Add a physical standby to a live cluster
  node_access.py            cluster command / ssh / psql, package inventory
  cleanup.py                Tear a cluster down
  cli.py                    Lifecycle commands: deploy, plan, status, remove
  ops_cli.py                Day-two groups: node, spock, db, service, package,
                            app, diff — registered into the same command tree

configuration/            Everything you configure
  inventory.example.json    Copy to inventory.json
  config16..19.env          Version pins per PostgreSQL major
  spock/                    zodan cross-wiring SQL (see its README)
  clusters/                 Saved state per deployed cluster (generated)

reports/                  Per-run HTML + JSON + text reports, and an index
dashboard/                Flask app, template, CSS and JS for the live view
logs/                     Per-run transcripts: deploy.log, <node>.log, steps.json
```

The `aspects/` and `deployment/` split is the point of the design: `aspects`
knows *how* to do things to a host, `deployment` decides *what* to do. Nothing
in `aspects` imports from `deployment`.

---

## Deployment modes

### Native packages (default)

Installs from the pgEdge repository. Spock is installed **first** on purpose: it
pulls in the matching pgEdge PostgreSQL server as a dependency, which guarantees
the two were built against the same tree. `contrib` is installed separately
because zodan's cross-wiring calls `dblink`.

Community PGDG repositories are disabled during prerequisites. Both PGDG and
pgEdge ship `postgresql<major>-*` packages, and if PGDG is enabled the resolver
can satisfy Spock's dependency from PGDG — which installs cleanly and then fails
to load `spock.so`.

```bash
./pg_deploy_cluster.sh --nodes 3 --pg-major 17 --spock-major 50 --channel release
```

### Manual build from source

Builds PostgreSQL and Spock on every host. Spock needs core patches, so the
order is fixed: the PostgreSQL tree is patched from `spock/patches/<major>/`
**before** it is configured, then Spock is built against the result with
`USE_PGXS=1`. A Spock built against an unpatched server compiles and then fails
at load time.

Needs an exact version, because it downloads a release tarball. Expect 20–40
minutes per host.

```bash
./pg_deploy_cluster.sh --mode source --pg-version 17.11 --spock-branch main
```

Patroni and etcd are *not* built from source: Patroni goes into its own
virtualenv (so it cannot break the system interpreter) and etcd is installed
from its official static release. Neither benefits from a source build, and
pulling in a Go toolchain for etcd would double the prerequisites.

---

## What a deployment does

```
 1  Connect to hosts               SSH, and probe each platform
 2  Install prerequisites          base tools, apt lock released, PGDG muted
 3  Configure pgEdge repository    (packages mode)
 4  Install PostgreSQL and Spock   spock first, then contrib for dblink
 5  Install Patroni and etcd
 6  Set up passwordless psql       .pgpass, pg_service.conf, pg_hba
 7  Configure and start etcd       1 or 3 members, then wait for quorum
 8  Write Patroni configuration    one config and one systemd unit per node
 9  Bootstrap Spock nodes          each becomes leader of its own scope
10  Add standby nodes              clone from their leader via pg_basebackup
11  Validate Patroni cluster       every scope has a leader, all members stream
12  Create Spock extensions        spock and dblink
13  Load zodan procedures          the cross-wiring library
14  Cross-wire Spock nodes         spock.add_node joins each node to every peer
15  Enable DDL replication         confirm the DCS settings are in effect everywhere
16  Verify replication             node visibility and subscription state
17  Collect health snapshot        seeds the dashboard and the report
```

Steps 3–5 are replaced by a single source-build step in `--mode source`.

### Settings every node starts with

These go into the Patroni DCS at bootstrap (step 8), so every member of every
scope — standbys, and a node added months later — runs them from its first
start:

| setting | value | why |
|---|---|---|
| `track_commit_timestamp` | `on` | last-write-wins conflict resolution needs commit times |
| `spock.enable_ddl_replication` | `on` | plain DDL is queued and replayed on every peer |
| `spock.include_ddl_repset` | `on` | a table created that way lands in the default replication set |
| `spock.allow_ddl_from_functions` | `on` | DDL issued from inside a function replicates too |
| `spock.conflict_log_level` | `debug2` | every resolved conflict is written to the server log |
| `log_min_messages` | `debug1` | low enough for those conflict lines, and Spock's worker lifecycle, to appear |
| `sync_replication_slots` | `on` — **spock60 on PostgreSQL 17+ only** | Spock 6 registers no failover-slots worker on 18 and yields to PostgreSQL's own on 17, so without this a standby carries no copy of the `spk_*` slots and the first unplanned failover leaves the promoted node with nothing for its peers to connect to. Spock 5 copies them with its own worker and is left alone. Harmless on a leader: the slotsync worker only runs in recovery |

Beside those parameters the same DCS block tells Patroni to leave Spock's
slots alone (`ignore_slots: type logical, plugin spock_output`). Patroni
drops any slot on a leader that it did not create and nobody holds open.
The peers' apply workers hold the `spk_*` slots open while the mesh runs,
but for the seconds after a crash restart or a promotion, before a peer
has retried, they are inactive, and a heartbeat in that window deleted
one on a live cluster: the peer's subscription stayed down until the slot
was recreated by hand. A cluster deployed before this line needs the entry
added once per scope with `patronictl edit-config`; it takes effect on the
next heartbeat, with no restart.

Step 15 then asks every Spock node what it is actually running, through
`SHOW`, and fails the deployment if any answer differs: a value in the DCS and
a value the server runs are two different facts, and only the second one
matters. It does **not** `ALTER SYSTEM` on a node that already reports the
settings — `postgresql.auto.conf` shadows the DCS for good, so that is kept
as a fallback for a node Patroni did not bootstrap, applied only to the
settings that are actually off.

`log_min_messages` is a default, not a requirement: `--logging --set
log_min_messages=warning` lowers it on a cluster where volume matters more
than detail. On a cluster deployed before these defaults existed, set them
through the DCS the same way the deployment does:

```bash
./pg_cluster_ctl.sh db guc-set spock.conflict_log_level debug2 --all-nodes
```

Every step is recorded whether it passes or fails, so a deployment that dies
half way still leaves a report that says how far it got and a per-node
transcript of every command.

### Cross-wiring

Cross-wiring goes through zodan's `spock.add_node` rather than raw
`node_create`/`sub_create`. `add_node` is cluster-aware — it discovers every
node already registered with the source and wires the newcomer to all of them in
both directions, with the sync-event handshakes that make joining a *live*
cluster safe. So adding the Nth node is always one call against node 1:

```
n1                       first node — nothing to wire
add_node(n1 -> n2)       n1 <-> n2
add_node(n1 -> n3)       n1 <-> n3, and n2 <-> n3
add_node(n1 -> n4)       ... and so on
```

`add_node` exits zero even when individual phases fail, so its
`Success rate: %100` line is checked explicitly. See
[`configuration/spock/README.md`](configuration/spock/README.md) for which zodan
revision goes with which Spock major, and why it matters.

### Passwordless psql

After a deployment, `psql` works from any host to any node without a password,
while the wire still uses `scram-sha-256` rather than `trust`:

```bash
psql -h 10.0.1.11 -p 5432 -U postgres -d postgres
psql service=n2          # named connections from pg_service.conf
```

`.pgpass` carries **every** node, not just the local one, because zodan's
cross-wiring and the health collector both connect outward from whichever node
they run on. `pg_hba` lists each node's address explicitly rather than opening a
wide CIDR, so the rule set stays as narrow as the cluster is.

---

## Commands

### Deploy

```bash
./pg_deploy_cluster.sh                                    # interactive
./pg_deploy_cluster.sh --nodes 3 --pg-major 17 --standby n1,n2
./pg_deploy_cluster.sh --nodes 3 --no-patroni                  # Spock mesh, no HA layer
./pg_deploy_cluster.sh --mode source --pg-version 17.11
./pg_deploy_cluster.sh --clean --nodes 2                  # wipe a previous run first
./pg_deploy_cluster.sh --dry-run --nodes 4                # plan only
./pg_deploy_cluster.sh --help
```

Passing **any** flag turns off the prompts, which is what CI should do.

### Status

```bash
./pg_cluster_status.sh                            # most recent cluster
./pg_cluster_status.sh --cluster demo
./pg_cluster_status.sh --cluster demo --json      # machine-readable
./pg_cluster_status.sh --cluster demo --report    # also write an HTML report
./pg_cluster_status.sh --list                     # what has been deployed
```

Exits non-zero when the cluster is not fully healthy, so it works directly as a
monitoring or CI check.

### Add a standby later

```bash
python3 -m deployment.cli add-standby --cluster demo --leader n2
python3 -m deployment.cli add-standby --cluster demo --leader n2 --host node-c
```

This is more than starting another Patroni instance: the new member's permanent
replication slot is added to the **live** DCS configuration (a slot declared in
the leader's `bootstrap` block would never be created, because bootstrap already
ran), and `.pgpass` and `pg_service.conf` on every host learn the new node.

### Tear down

```bash
python3 -m deployment.cli remove --cluster demo             # data, configs, etcd state
python3 -m deployment.cli remove --cluster demo --purge     # also uninstall packages
```

`remove` stops Patroni before touching anything, so no surviving member tries to
fail over into a data directory that is being deleted. Hosts that cannot be
reached are reported and left untouched rather than aborting the teardown.

When there is no cluster state to remove — a deployment that failed halfway, or
a state file that was deleted — clean the machines themselves instead:

```bash
./pg_deploy_cluster.sh --cleanup                 # ask first, then scrub every host
./pg_deploy_cluster.sh --cleanup --purge --yes   # also uninstall packages, no prompt
```

`--cleanup` works from the inventory rather than from saved state: it finds the
`patroni-*` units on each host, stops and deletes them, kills anything still
serving out of the data root, purges etcd, and removes the data directories,
`/etc/patroni`, the generated `.pgpass` and `pg_service.conf`, and any saved
cluster state that described only those hosts. It asks you to type `wipe`
before doing any of it unless `--yes` is given.

---

## Source builds and pre-releases

A source build fetches one tarball from the PostgreSQL mirror, so it needs an
exact version. The prompt asks the mirror what exists rather than guessing:

```
4) Which PostgreSQL version?
   Major version (16, 17, 18 or 19) [17]: 19
   A source build downloads an exact release tarball.
   Published for 19: 19beta1 19beta2 19beta3

   Exact version to build [19beta3]:
```

A major that has not reached release has only pre-releases — there is no
`19.0` to download — so `19beta3` is as exact as it gets and is accepted
everywhere a version is: it installs to `/opt/pgedge/pg19`, and version
comparisons order it correctly (`19beta1 < 19beta3 < 19.0`). A version the
mirror does not carry is refused at the prompt, and again before the download
on the host:

```
PostgreSQL 19.0 is not published at https://ftp.postgresql.org/pub/source/...
Available for 19: 19beta1, 19beta2, 19beta3 — the newest is 19beta3.
```

Without a network on the control machine the prompt accepts what you type and
the check on the host still catches it.

---

## Synchronous or asynchronous standbys

A standby replicates asynchronously by default: commits never wait, and a
failover can lose the last few. Synchronous replication holds each commit until
a standby confirms it, at the cost of a round trip per write. The deployment
asks once a standby is requested, and `--add-node --role standby` asks again for
that scope:

```
   Synchronous replication to the standby? (y/n) [n]: y
   How many standbys must confirm each commit [1]: 1
   Refuse writes when no standby is available? (y/n) [n]: n
```

or, without the prompts:

```bash
./pg_deploy_cluster.sh --nodes 2 --standby n1,n2 --sync-mode sync --sync-count 1
./pg_deploy_cluster.sh --add-node n1s1 --role standby --leader n1 --sync-mode sync
```

The answers become Patroni's own settings, in the DCS of the scope they apply
to:

```yaml
synchronous_mode: on          # off (default), on, or quorum
synchronous_node_count: 1     # standbys that must confirm each commit
synchronous_mode_strict: false
```

Patroni computes `synchronous_standby_names` from these — never set it by hand.

Three things worth knowing:

- **It is per scope.** Each Spock node leads its own Patroni scope, so the mode
  belongs to one node and its standbys. A scope with no standby is left
  asynchronous whatever you ask for: under `synchronous_mode_strict` such a
  scope would refuse writes forever.
- **Without `--sync-strict`, synchronous degrades to asynchronous** when no
  standby is available, so writes continue but are no longer guaranteed to be
  replicated. With it they block instead — durability over availability.
- **These live in the DCS, not in a file.** A new scope gets them from
  `bootstrap.dcs`; a running one is changed through `patronictl edit-config`,
  which is what `--add-node --role standby --sync-mode ...` does for you, after
  the standby is streaming.

`quorum` (Patroni's quorum-based commit, where any N of the standbys may
confirm) is accepted wherever `sync` is.

## Without Patroni

Patroni and etcd are there to keep each node up and to promote a standby. A
test mesh, or a cluster whose nodes are already supervised some other way,
may not want them. The deploy script asks (question 5, *Should Patroni manage
the nodes?*, default yes); the flag is `--no-patroni`.

```bash
./pg_deploy_cluster.sh --nodes 3 --no-patroni
```

What changes:

- **Each node is initialised and started by the tool**: `initdb` with the
  same settings Patroni would have put in the DCS (Spock's GUCs, logging,
  preload libraries, edge-sync if asked for), `pg_hba.conf` built from the
  plan, the superuser password set at `initdb` time, then `pg_ctl start`.
  `postgresql.conf` lives in the data directory and is the node's own; the
  tool never rewrites it, so `ALTER SYSTEM` and hand edits persist.
- **No etcd, no Patroni packages**, no REST ports in use, no scopes. The
  plan's `ha` field records `none`, and the component table has no Patroni
  or etcd row.
- **No standbys.** `--standby` is refused at plan time and
  `--add-node --role standby` afterwards: a standby is cloned, streamed to
  and promoted by Patroni. The `failover` health check declines, and
  `service switchover`, `service reinit`, `--repair-failover` and
  `auto-repair` say why.
- **Nothing restarts a node that stops.** There is no systemd unit; after a
  reboot or a crash, `./pg_cluster_ctl.sh service start --node n1` brings it
  back, and `pg_cluster_status.sh` says so when it finds one down.
- **`service` acts on PostgreSQL by default** (`--component postgres` is
  implied; `patroni` and `etcd` are refused with a message). `start`, `stop`,
  `restart`, `reload` and `logs` go through `pg_ctl`; `enable` and `disable`
  have nothing to act on. `db guc-set` writes with `ALTER SYSTEM` and
  `guc-reset` with `ALTER SYSTEM RESET`.
- **Growing and shrinking work the same way**: `--add-node` initialises and
  starts the newcomer and widens `pg_hba` on the others with a reload;
  `--remove-node` stops it and, with `--wipe-data`, removes its directory.
  `--cleanup` stops the servers instead of Patroni.

Everything about Spock is unchanged: cross-wiring, DDL replication, the
`spock`, `lolor`, `snowflake` and `ace` health checks, `diff`, `app`, and the
deep-test skills other than `failover-deep-test`.

### When zodan reports less than 100%

zodan tallies its subscriptions the instant it finishes, so the reverse one it
created seconds earlier is often still `initializing` — a two-node join
routinely ends at `Success rate: %50.0` with `With errors/issues: 0`. That is
not a failure, and the deployment no longer treats it as one: it reads zodan's
own error count, then waits for every subscription on both nodes to report
`replicating`, and fails only if one never does or zodan counted a real error.

---

## What the plan says it will install

`--dry-run`, and the preview every deployment prints before it starts, list
every component with its version and where it lands:

```
COMPONENT   VERSION                    SOURCE                             INSTALLS TO
----------  -------------------------  ---------------------------------  ------------------------
PostgreSQL  18.6 (exact)               ftp.postgresql.org source tarball  /opt/pgedge/pg18
spock50     v5_STABLE (branch or tag)  github.com/pgEdge/spock            /opt/pgedge/pg18
Patroni     latest on PyPI             pip                                /opt/pgedge/patroni-venv
etcd        3.5.17                     github.com/etcd-io/etcd release    /usr/bin/etcd
lolor       v1.2.3 (branch or tag)     github.com/pgEdge/lolor            /opt/pgedge/pg18
ace         main (branch or tag)       github.com/pgEdge/ace              /usr/local/bin/ace [1]

  [1] Go toolchain in /usr/local/go

  Sources are cloned and compiled under /opt/pgedge/build; only the results are installed.
```

A compile runs for ten to forty minutes per host, so the deployment shows
that it is alive rather than going quiet: each configure and make writes to
`/opt/pgedge/build/build.log` on the host, and once a minute the console
prints the step, the time it has taken, and the last line of that log.

```
    n1: make PostgreSQL … 4m00s  gcc -O2 ... -c heapam.c
    n1: make PostgreSQL … 5m00s  gcc -O2 ... -c nbtree.c
    n1: make PostgreSQL done in 5m41s
```

A step that fails stops with the last sixty lines of the log; one that is
still running after its limit is a timeout, not a wait. When the host is
done the whole log is copied to `logs/<run-id>/<host>-build.log` beside
`deploy.log`.

The version column says where its number came from, because the difference
matters. `expected` is a pin from `configuration/config<major>.env` — a
reference point, not a gate: the deployment installs what the channel offers
and records the result, and comparing the two afterwards is what the pin is
for. `exact` was asked for explicitly and the deployment fails without it. A
branch or tag is a git ref. `channel decides` means it is genuinely not
knowable until the package manager runs, which is the honest answer for a
packaged extension — a confident number there would be a guess.

Before the hosts are probed, a packaged install could land in either family's
prefix, and the two disagree about every path and half the package names.
Printing both in every cell turns the table into a wall, so one family is shown
and the assumption is stated in a line above it — never left implicit. Once the
hosts are probed, that line disappears and the real names appear. A source
build never gets the caveat at all: it installs to `/opt/pgedge` whatever the
distribution is.

Anything too long for its column becomes a numbered note under the table rather
than stretching it past the width of a terminal.

Then you are asked whether to go ahead:

```
Start the deployment of 'pgedge'? [yes/no]:
```

Only `yes` or `y` starts it; anything else stops with nothing changed. The
question is skipped by `--yes`, and when stdin is not a terminal — a prompt
nobody can answer would hang a scripted run. `pg_deploy_cluster.sh` asks its
own version of this after the plan preview and passes `--yes` through, so you
are never asked twice; a flag-driven run of the script has no prompt of its
own, and gets this one.

---

## What it reports when it finishes

The deployment ends with the counterpart of the plan summary — the same rows,
with what actually landed:

```
PostgreSQL Cluster Setup Summary

COMPONENT   VERSION           BUILT / INSTALLED FROM             RESULT
----------  ----------------  ---------------------------------  ----------
PostgreSQL  18.6              ftp.postgresql.org source tarball  OK
spock50     5.0.11            github.com/pgEdge/spock@v5_STABLE  OK
Patroni     latest on PyPI    pip                                OK
etcd        3.5.17 (planned)  github.com/etcd-io/etcd release    OK
lolor       v1.2.3 (planned)  github.com/pgEdge/lolor@v1.2.3     FAILED [1]
snowflake   2.0               github.com/pgEdge/snowflake@main   OK
ace         1.0.3             github.com/pgEdge/ace@main         OK

Replication

WHAT           DETAIL                                   RESULT
-------------  ---------------------------------------  ------
Cross-wiring   2 Spock nodes, 2 subscriptions (n1, n2)  OK
Standby nodes  1 across 1 scope(s)                      OK
  n1 -> n1s1   synchronous, Sync Standby/streaming      OK

  [1] Create optional extensions: ERROR: could not open extension control file "lolor.control"

  Full output for every step: /root/.../logs/<run>/deploy.log
  Per-node output: /root/.../logs/<run>/<node>.log
```

A version with no qualifier is what the component reported about itself once it
was running. `(planned)` means nothing confirmed it — the row shows what was
asked for, not what is there.

The result column distinguishes three things that are easy to conflate. `OK` is
done. `FAILED` carries a numbered note naming the step and its error, and the
footer points at the log to read. `not reached` means an earlier failure
stopped the run before this was attempted — a build that dies compiling
PostgreSQL has one problem, not six, and marking the rest as failures would
bury it.

Attribution is per component rather than per step, because one step installs
several things. If `Create optional extensions` fails on lolor but snowflake
has already reported its version, snowflake is `OK` and only lolor is `FAILED`.
The exception is PostgreSQL in a source build: `--pg-version` puts a number in
the plan before anything is compiled, so that number is never treated as
evidence the build succeeded.

---

## Optional add-ons

Three pgEdge add-ons can be installed with the cluster. None is on by default —
`--pg-extensions` is `none` unless you say otherwise, and a cluster that asks
for none never touches any of this.

```bash
./pg_deploy_cluster.sh --pg-extensions pgedge-lolor,pgedge-snowflake,pgedge-ace
./pg_deploy_cluster.sh --pg-extensions pgedge-lolor:source@v1.2.0
./pg_deploy_cluster.sh                      # the prompts ask, one at a time
```

**lolor** stores large objects in its own schema instead of the catalog, so
Spock can replicate them; it needs PostgreSQL 16 or newer. **snowflake** gives
`int8` sequences that embed a node id, so multi-master nodes cannot generate
colliding keys. **ACE**, the Active Consistency Engine, compares nodes and
repairs the differences.

Each entry is `name[:mode[@ref]]`. The mode is `packages` or `source` and
defaults to the cluster's own `--mode`, which is almost always what is meant: a
source-built cluster has no pgEdge repository to install a package from. A
`@ref` picks the branch or tag to build and only applies to a source build —
a package arrives at whatever version the channel carries, so a ref there is
refused rather than silently ignored.

### Two different kinds of thing

lolor and snowflake are PGXS extensions: compiled against one PostgreSQL,
installed into its prefix, and created inside a database. ACE is a Go
command-line tool that talks to the cluster from outside it, so it is
independent of the server version — one package name for every PostgreSQL and
both families, no `CREATE EXTENSION`, and no node identity.

| | RHEL | Debian/Ubuntu |
|---|---|---|
| lolor | `pgedge-lolor_<major>` | `pgedge-postgresql-<major>-lolor` |
| snowflake | `pgedge-snowflake_<major>` | `pgedge-postgresql-<major>-snowflake` |
| ace | `pgedge-ace` | `pgedge-ace` |

Building an extension is what both repositories document: clone at the ref, put
`pg_config` on `PATH`, then `make USE_PGXS=1` and `make USE_PGXS=1 install`.
Against a packaged server that also installs the `-devel`/`-dev` package, for
the headers. Neither extension needs `shared_preload_libraries`, so neither
costs a restart.

**lolor must be preloaded.** It refuses to be loaded on demand — `CREATE
EXTENSION`, `LOAD` and any call into it fail with `lolor must be loaded via
"shared_preload_libraries"`, because the hook that protects large objects when
the extension is dropped is only in every backend when the library is
preloaded. A cluster that asks for lolor therefore gets it in
`shared_preload_libraries` from its bootstrap block, alongside spock, before
the server first starts. snowflake and ACE need no such thing. Adding it to a
cluster that is already running costs a restart, and the error says which
command to run.

Building ACE is what its README documents: `go build -o ace ./cmd/ace/`, with
the binary installed to `/usr/local/bin/ace`.

Which Go it needs is read from the checkout's own `go.mod` rather than assumed
here — a constant would be a guess about someone else's repository, and ACE
raised its minimum to 1.26.10 while this file still said 1.26.0. A host whose
Go satisfies that keeps it, whatever shipped it; otherwise the official release
tarball for exactly that version is unpacked into `/usr/local/go`. The build
also runs with `GOTOOLCHAIN=auto`, so Go can fetch the toolchain itself when it
can reach the proxy: Red Hat's packages default that to `local`, which turns a
version Go could have downloaded into

```
go: go.mod requires go >= 1.26.10 (running go 1.26.7; GOTOOLCHAIN=local)
``` An ACE-only build installs git and little else: it
compiles against nothing of PostgreSQL's, so the C toolchain and the server
headers would be a lot of installing for no reason.

### When they are created

Installing and creating happen at opposite ends of the deployment, and the gap
between them is not incidental. zodan's `add_node` verifies that the node it is
joining is clean: a database carrying the lolor schema — or in fact any user
table at all — is refused outright. So the packages and binaries go onto the
hosts early, and `CREATE EXTENSION` runs only after every node has been
cross-wired. The same applies to `--add-node`: a joining node is installed,
wired in, and only then given the extensions, which is also why that path
tolerates finding the tables already there, arrived through zodan's structure
sync.

### The node identity

Both carry a GUC naming the node — `lolor.node` (1 to 2^28) and
`snowflake.node` (1 to 1023) — and in a multi-master cluster those values must
differ. lolor's range is small because the value is encoded in the four low
bits of every large-object OID it generates, so a cluster of more than fifteen
Spock nodes cannot use it, and a node named `n20` takes its number from its
position rather than its name. snowflake's default is invalid on purpose: a node with the extension
but not the setting raises on the first `nextval()`.

Setting one is less direct than it looks. `lolor.node` does not exist until
lolor's shared library has run its `_PG_init`, and `ALTER SYSTEM` validates
against the GUCs the *current session* knows — so setting it before the
extension exists fails with `unrecognized configuration parameter`, and
creating the extension first is not enough either, because `CREATE EXTENSION`
does not load the library into the session. The deployment therefore creates
the extension, then issues `LOAD` and `ALTER SYSTEM` as two statements of one
psql session, where the second can see what the first defined. The value lands
in `postgresql.auto.conf`, which later backends read as a custom placeholder
whether or not the library is loaded.

The value is the number in the node's name rather than its position in the
cluster — remove `n2` and `n3` would otherwise slide into a number another node
is already generating ids under. Afterwards the GUC is read back from every
server and the deployment fails if two of them match. A standby deliberately
inherits its leader's number: it is a byte-for-byte copy, and a promotion must
not change the number the ids issued before it were generated under.

For lolor, `lolor.pg_largeobject`, `lolor.pg_largeobject_metadata` and, from
lolor 2.0.0, `lolor.pg_largeobject_description` are added to the default
replication set once the extension exists. Without that step
lolor is installed and inert — large objects land in its schema and replicate
nowhere, which is the one thing it exists to fix.

Neither applies to ACE: it has no GUC and no tables of its own.

### Adding one to a cluster that is already running

```bash
./pg_deploy_cluster.sh --add-component pgedge-ace
./pg_deploy_cluster.sh --add-component pgedge-lolor,pgedge-snowflake --restart
```

Installed on every host, then created on every Spock node with its own
identity, then — for lolor — its tables joined to the default replication set.
The cluster's saved state records them, so a later `--add-node` gives the
joining node the same thing. Naming a component the cluster already has checks
it is complete rather than redoing it, and does not change the ref it was built
from, so a half-finished run can simply be repeated.

**lolor costs a restart.** It has to be in `shared_preload_libraries`, which
PostgreSQL reads only at startup, so the sequence is: install → extend the
preload list through the DCS, once per scope → restart → create. The preload
list is *extended*, never replaced; setting it to just `lolor` would unload
spock and take replication with it. Without `--restart` the run stops after
configuring and reports `incomplete` with the commands to finish — everything
is installed and a restart is all that is left, which reads differently from a
failure. With it, nodes restart one at a time so the cluster keeps serving.

Either way it ends with the state of every node, because "configured" and
"loaded" are different answers and the gap between them is exactly an
outstanding restart:

```
  NODE         IN THE DCS             LOADED NOW
  ------------ ---------------------- ----------------------
  n1           spock,lolor            spock,lolor
  n2           spock,lolor            spock
```

`n2` there is configured but has not restarted, and `CREATE EXTENSION lolor`
on it would still fail with `must be loaded via "shared_preload_libraries"`.
The DCS column comes from `patronictl show-config`, not from `SHOW`: a `SHOW`
answers what the running backend loaded, which for a restart-only setting is
the old value, so it cannot tell "configured, waiting" from "never
configured". Every *node* is checked, not every scope — a standby has to load
the library too, or it cannot replay what its leader writes. After a restart
the check runs again rather than assuming it worked.

ACE and snowflake need no restart: ACE is a binary beside the cluster, and
snowflake loads on demand.

A node added later with `--add-node` picks up whatever the cluster asked for,
from the same source and the same ref, and is given its own node number.

For lolor there is an ordering that matters, and it is not the obvious one.
Before the new node is configured, `--add-node` **probes the source node** for
what is actually installed — not what the saved state records, since the two
differ when an extension was created by hand — and makes sure the joining node
preloads it. That has to be settled before the node starts, because
`shared_preload_libraries` is read at startup, and because zodan's structure
sync replays `CREATE EXTENSION lolor` on the new node, which fails without it.
The preload is then verified before the join rather than discovered inside it:
a failure during `add_node` leaves the node half-registered, while a failure
before it leaves the node merely started.

lolor is then **created before the join**, because zodan requires it:

```
Exiting add_node: Source node replicates lolor tables but database postgres on
new node does not have the lolor extension installed. Please run
CREATE EXTENSION lolor on the new node first.
```

Its prerequisite counts `spock.tables WHERE nspname = 'lolor' AND set_name IS
NOT NULL` on the *source*, and if that is non-zero the joining node must have
the extension. Having it is fine as long as the joiner's own `lolor` tables are
empty — which a node that has just bootstrapped satisfies — so the data from
the source can be synchronized into them.

Every other extension is still created **after** the join, once the structure
sync has had its say; the step afterwards finds whatever is already present and
only assigns the node its identity.

> The rule differs by Spock version. Spock 5's zodan refused a joining node
> that had lolor at all; Spock 6's requires it when the source replicates lolor
> tables. The check is read from the source node at run time rather than
> assumed, so both behave correctly.

ACE is installed but not configured — it needs a `pg_service.conf` with a
`[cluster]` section and one `[cluster.node]` section per node, which it
generates itself with `ace cluster init` and `ace config init`. See its
[configuration docs](https://github.com/pgEdge/ace/blob/main/docs/configuration.md).

---

## Growing a running cluster

```bash
./pg_deploy_cluster.sh --add-node n3                        # asks role and version
./pg_deploy_cluster.sh --add-node n3 --role leader --pg-version 17.11
./pg_deploy_cluster.sh --add-node n1s1 --role standby --leader n1
./pg_deploy_cluster.sh --add-node n3 --host node-d --source n2
```

## Shrinking a running cluster

```bash
./pg_deploy_cluster.sh --remove-node n3                     # asks to confirm by name
./pg_deploy_cluster.sh --remove-node n3 --wipe-data --yes
./pg_deploy_cluster.sh --remove-node n1s1                   # a standby
```

It tells you which of the two removals this is before asking, because they are
not the same operation — `node remove` below describes what each one does. The
rest of the cluster keeps serving throughout: survivors are reloaded, never restarted, and no step touches
a peer's PostgreSQL. Removing the last Spock node is refused — that is a
teardown, and `--cleanup` does it properly.

It asks two questions, unless the flags answer them:

**What should the node be?** A *Spock node* (`--role leader`) is a multi-master
peer: prepared, bootstrapped as the leader of its own Patroni scope, and
cross-wired to every existing node in both directions, so it accepts writes like
any other. A *standby* (`--role standby --leader n1`) is a physical replica of
one existing node, which Patroni can promote if that node fails; it never
replicates a different node's data, so the leader it follows must be a Spock
node.

**Which PostgreSQL version?** It defaults to the cluster's. A newer version is
allowed — Spock replicates logically, so a newer node can read an older peer's
stream — but an *older* one is refused, at the prompt and again before any
package is installed:

```
PostgreSQL 17.4 is older than the cluster's 17.11. A new node must run the
same version or newer — pass --pg-version 17.11 or later.
```

The same check runs against whatever is already installed on the target host, so
adding a node onto an existing machine running an older server fails before it
touches anything. A standby is not asked: a physical replica is a byte-for-byte
copy and runs its leader's version, so `--pg-version` is rejected there.

Binaries are found per major (`/usr/pgsql-18/bin`, or `/opt/pgedge/pg18/bin` for
a source build), so asking for a newer major on a host that already runs the
cluster's installs that major alongside the existing one rather than reusing it.
**Which Spock?** It defaults to the cluster's major, and a source-built cluster
also asks which branch or tag of [spock](https://github.com/pgEdge/spock) to
compile — defaulting to the branch that major is developed on (`v5_STABLE` for
spock50, `main` for spock60), or to the branch the cluster itself was built from
when the major is unchanged — useful for trying a fix or a release candidate on one node.

The zodan procedures come from the same branch **or tag** as the node's Spock —
build from `v5.0.5` and you get `v5.0.5`'s zodan, whose version floor matches
that release rather than a later one's:
`samples/Z0DAN/zodan.sql` out of the source checkout when there is one, else
fetched from that branch on GitHub, else the copy bundled in
`configuration/spock` so an air-gapped host still works. The name in
`configuration/config<major>.env` is that fallback, not an override: it is set
for every install, so letting it outrank the ref you built from would hand a
5.0.5 cluster a script that requires 5.0.9. Naming your own file with
`--zodan-sql` still wins outright. A spock60 node
therefore loads zodan from `main` and a spock50 node from `v5_STABLE`, matching
the replication API those procedures call.

That pairing is what makes a **mixed-version add** work: a spock60 node can
join a spock50 cluster, because the zodan on `main` allows a new node to run
the same or a newer major.minor than every existing node — its sync worker can
read an older provider's stream, not the other way around. The reverse is
refused up front, as is any add where an existing node runs Spock older than
5.0.9. So a cluster migrates majors one node at a time; until the rest follow,
it is mixed, and the run says so. (The `v5_STABLE` zodan requires an exact
major.minor match, which is why the branch the script comes from matters.)

Spock lives inside a PostgreSQL prefix, so a node cannot change the Spock of a
prefix that running nodes are already using — give it its own `--pg-version`,
or take the cluster's Spock.

A source-built cluster compiles the major it needs: PostgreSQL and Spock are
built into `/opt/pgedge/pg<major>` alongside the existing installation, which
takes 20-40 minutes and leaves the other nodes untouched. That path needs an
exact version to fetch a tarball for, so `--pg-version 18` is refused where
`--pg-version 18.6` works. The cluster's own `PATH`, client symlinks, Patroni
and etcd stay pointed at its original major; only the new node uses the new
one, through its own `bin_dir`.

Every existing node's `pg_hba` and `.pgpass` learn about the newcomer and are
reloaded in place — the cluster stays up throughout.

`--host` takes a name from the inventory, including one the cluster has never
used: a machine that is not part of the cluster yet is prepared from scratch.
Without it the node lands on a host that has no Spock node, or — if they all do
— on the least loaded one, on its own port. `--source` picks the node the join
runs through (the first Spock node by default); it must be a Spock node, not a
standby.

This is the same operation as `./pg_cluster_ctl.sh node add`, which also lets
the name default to the next free `nN`.

---

## Validating a Spock change on the deployed cluster

A pull request to Spock is usually tested in a throwaway two-node sandbox.
That proves it compiles and its regression suite passes; it cannot show what
the change does under Patroni failover, across three peers, beside lolor and
snowflake, or on packaged PostgreSQL. The cluster this tool deploys can, and
`spock rebuild` is how a change gets onto it:

```bash
./pg_cluster_ctl.sh spock version                           # what runs now
./pg_cluster_ctl.sh spock rebuild --ref pull/626/head --yes # a PR
./pg_cluster_ctl.sh spock rebuild --ref v5_STABLE --yes     # a branch, tag or sha
```

`--ref` takes anything git can fetch: a branch, a tag, a commit, or a GitHub
pull request as `pull/<N>/head`. The command builds on every host against
that host's own `pg_config` — packaged or source-built — then restarts
PostgreSQL on every node one at a time through `patronictl`, runs
`ALTER EXTENSION spock UPDATE` where the SQL version moved, and prints what
each node loads before and after. A build that fails on any host restarts
nothing: half a cluster on the new module is worse than all of it on the old.

`spock version` shows three things per node that are easy to conflate:
`loaded` (what the library reports), `extension` (what the catalog has
created), and `available` (what the control file offers). A gap between the
last two means an update is outstanding; nodes that disagree on the first is
a cluster running two Spocks.

The previous ref is recorded in the cluster state, so a source-built cluster
goes back with the same command. A packaged cluster goes back by reinstalling
the package, which the output spells out.

For a cluster deployed from the PR's branch already, there is nothing to
rebuild: `./pg_deploy_cluster.sh --health_check spock --pr <link>` runs the
suites and has Claude review and attack the change, described under
[component health checks](#validating-a-spock-pull-request-on-the-cluster).

The workflow around this — reading the PR, choosing scenarios the topology
makes possible, before/after comparison, restore, report — is a Claude Code
skill in [.claude/skills/spock-pr-on-cluster/](.claude/skills/spock-pr-on-cluster/SKILL.md).
In a session in this repository: *"validate spock PR 626 on my cluster"*.
The skill refuses a cluster whose Spock major does not match the PR's base
branch; deploy `3-node-extensions-source` (Spock from `main`) for a PR
against `main`.

A second skill, [.claude/skills/failover-deep-test/](.claude/skills/failover-deep-test/SKILL.md),
goes further than the `failover` health check on a cluster that has a
standby: *"test failover in depth on my cluster"* or `/failover-deep-test`
in a Claude Code session here. It checks the slot copies on an idle
primary, fails over under pgbench load, writes through the promoted
standby, waits for the old leader to rejoin and regain its copies, tries
the switchover guard, fails over twice in a row, kills a postmaster, stops
the standby under synchronous mode, and restores the scope, reporting each
finding as a Spock bug, a bug in this tool, or a limitation of the
topology. It stops Patroni and promotes the standby, so not on a cluster
anyone is using.

[.claude/skills/spock-deep-test/](.claude/skills/spock-deep-test/SKILL.md)
is the multi-master counterpart: *"test spock in depth on my cluster"* or
`/spock-deep-test`. It writes DDL and DML from every node, forces the four
conflict shapes and checks `spock.resolutions` and convergence, exercises
delta-apply counters, Snowflake sequences, no-primary-key and partitioned
tables, runs pgbench from every node at once, takes a peer down while the
others write, breaks the apply on one node and recovers it, filters by
replication set, uses repair mode, read-only mode and table resync, and
restores everything. Not at the same time as the failover skill.

Three more do the same for the optional components, each starting where
its health check stops:
[lolor-deep-test](.claude/skills/lolor-deep-test/SKILL.md) (the whole
large-object API from every node, 64 MiB and thousand-object batches,
concurrent updates and an update racing an unlink, the drop guard, space
after unlink), [snowflake-deep-test](.claude/skills/snowflake-deep-test/SKILL.md)
(the node id in every id, fifty thousand concurrent inserts per node with
no duplicate, a million-id loop, converting a serial table, ids minted by
a promoted standby) and [ace-deep-test](.claude/skills/ace-deep-test/SKILL.md)
(every kind of planted row, schema and repset divergence detected by both
the `ace` binary and `diff`, scoping by predicate and bucket, repair with
and without truncation, dry run, rerun, a million-row table). Invoke them
as `/lolor-deep-test`, `/snowflake-deep-test`, `/ace-deep-test`.

## Component health checks

Once a cluster is up, each component can be asked whether it works *there*:

```bash
./pg_deploy_cluster.sh --health_check spock,lolor,snowflake,ace
./pg_deploy_cluster.sh --health_check all --stop-on-failure
./pg_cluster_ctl.sh ... # or: python3 -m deployment.cli health-check --components spock
```

Each component works in its own directory under
`/opt/pgedge/regression/<component>` and is reported separately; one failing
neither stops the next nor disturbs its artefacts.

```
COMPONENT  REF        RESULT   DETAIL
---------  ---------  -------  ---------------------------------
spock      in-tree    PASSED   8/8 passed
lolor      in-tree    PASSED   4/4 passed
snowflake  in-tree    SKIPPED  needs the snowflake extension in postgres on n1
ace        installed  FAILED   2/3 passed, 1 failed
```

### Validating a Spock pull request on the cluster

With a cluster deployed from the branch under review, `--pr` turns the
health check into a verdict on the change. Nothing is rebuilt:

```bash
./pg_deploy_cluster.sh --health_check spock --pr https://github.com/pgEdge/spock/pull/626
./pg_deploy_cluster.sh --health_check spock,lolor --pr 626 --no-review
```

The run, in order: read the PR from GitHub and refuse it if its base branch
is another Spock major than the cluster runs, since the cluster then cannot
be carrying the change; check every node loads the same build; run the
named suites; then start Claude Code on this machine with the PR, the
cluster's node list and the suite results, and the two skills to follow.
Claude reads the change the way `spock-pr-validation` does, and tries to
break it on the running cluster the way
[spock-pr-on-cluster](.claude/skills/spock-pr-on-cluster/SKILL.md) does:
the PR's own trigger verified on every peer, under failover where a node
has a standby, on the apply side, through an apply worker restart, inside
transactions, with the feature GUC off, in a loop, from a non-superuser,
with `diff all` and a log grep after each. It is allowed only the
read-and-scenario sub-commands of this repository's scripts and GitHub:
no `node add`, no `spock rebuild`, no `package`, no shell to the hosts,
no `pg_ctl`, no docker or initdb on the laptop. Every call it makes carries
`--cluster <name>` so it reaches the cluster this run is about and not
whichever was deployed last, and it must confirm the node list before the
first scenario. It drops what it creates, writes `claude-report.md` beside
the log and ends with a verdict line naming the cluster and the nodes the
scenarios ran on. A verdict that names another cluster, nodes this one
does not have, or no node at all is not accepted: the result is
`INCONCLUSIVE`, whatever the verdict said.

```
ALL GOOD

COMPONENT       RESULT  DETAIL
--------------  ------  ------------
spock           PASSED  8/8 passed
spock-upstream  PASSED  41/41 passed

  Review: PASS — the queued DDL reached every peer and survived a switchover (9 scenario(s))
  Claude's report: logs/pgedge-pr-626-20261110T101500/claude-report.md
  Report: logs/pgedge-pr-626-20261110T101500/report.md
```

`ALL GOOD` needs both halves: every suite passed and Claude found nothing.
Otherwise every failed suite and every finding is listed, the verdict is
`FAIL`, and the exit code is non-zero. A review that could not reach the
behaviour the PR is about, or a Claude that did not answer, is
`INCONCLUSIVE`, never good. `--no-review` runs only the suites. Claude Code
must be on this machine's PATH as `claude`, or named in `CLAUDE_CMD`; a
review may take up to `CLAUDE_PR_TIMEOUT` seconds (an hour by default).

### What each check actually tests

This differs per component and changes how a result should be read.

| component | what runs | runs against |
|---|---|---|
| spock | 8 cases in `aspects/health_check/suites/spock/`, via psql + dblink | **the deployed mesh** |
| spock-upstream | upstream `tests/regress` (40+ cases), cloned fresh at the cluster's branch each run, `make regresscheck` | a scratch instance on the host, **with the Spock library the nodes run** |
| lolor | 4 cases in `aspects/health_check/suites/lolor/`, the same way as spock | **the deployed mesh** |
| lolor-upstream | upstream `sql/` + `expected/`, cloned fresh at lolor's ref each run, `make installcheck` | a scratch instance on the host, **with the lolor library the nodes run** |
| snowflake | 4 cases in `aspects/health_check/suites/snowflake/`, the same way as spock | **the deployed mesh** |
| snowflake-upstream | upstream `sql/` + `expected/`, cloned fresh at snowflake's ref each run, `make installcheck` with `--temp-instance` | a scratch instance on the host, **with the snowflake library the nodes run** |
| ace | the installed `ace` binary: `spock-diff`, `schema-diff public`, `repset-diff default` | **the deployed nodes** |
| ace-integration | upstream `tests/integration/*.go` via `go test` | **its own containers** — by name only, never in `all` |
| failover | 4 scenarios in `aspects/health_check/failover.py`: the standby's slot copies, an unplanned failover, a switchover back, cleanup | **the deployed scope and its peers** — by name only, never in `all`, because it stops a leader |

A component's name means everything that checks it: `--health_check spock`
runs `spock` *and* `spock-upstream`; `lolor` and `snowflake` run both of their
halves. Either
half can be asked for alone by its full name; `upstream` means every
`-upstream` suite; `all` is everything except `ace-integration` and
`failover`.

### The upstream suites: fetched fresh, every run

`spock-upstream`, `lolor-upstream` and `snowflake-upstream` are cloned at the start of
every run, so the cases are whatever upstream has *today* for the line this
cluster was built from — never a copy that drifts. The ref follows the
cluster, not the newest commit anywhere: a spock50 cluster gets `v5_STABLE`,
a spock60 one `main`, a source build the exact tag it named; lolor and
snowflake get the tag of a source build or their default branch. A newer
suite would test behaviour the installed extension does not have, and the
failures it produced would be about version skew rather than the cluster.

Read an `-upstream` verdict for what it is. These suites start a scratch
instance — spock's `regresscheck` target does it by hand, lolor's Makefile
forces `--temp-instance` even for `installcheck`, and for snowflake this tool
passes it —
with the **installed** library preloaded. So they prove the build your nodes
run passes its own tests, on this host, in isolation. They do not touch the
mesh; the in-tree `spock`, `lolor` and `snowflake` cases are for that. The report prints
the distinction under the table rather than leaving it to be inferred:

```
spock-upstream ran against a scratch instance on the host, with the Spock
library the nodes run, not against this cluster.
```

Two mechanics worth knowing. The checkout is handed to the database user and
`make` runs as that user, because pg_regress's `initdb` refuses to run as
root. And for spock only `regresscheck` is ever invoked, never `check`:
upstream's `check` is `check: install regresscheck`, and on a cluster host
the `install` half would put the checkout's `spock.so` over the one every
node is running.

### spock, lolor and snowflake: cases written for a cluster that is already running

Neither upstream suite can be pointed *at* a deployed cluster, for reasons
worth recording. Spock's `tests/regress` builds the thing it tests: `init.sql`
creates the nodes and the subscription, after creating passwordless roles that
only authenticate under the `trust` pg_hba upstream ships for its throwaway
instance. Against a real cluster every connection as `super` fails and the
thirty-eight cases after `init` fail with it. Worse, upstream's `check` target
is `check: install regresscheck` — run on a cluster host it would install that
checkout's `spock.so` over the one every node is running. lolor's Makefile
forces `--temp-instance` even for `installcheck`, on purpose: its drop guard
needs the library preloaded and its suite creates cluster-global roles. So it
tests one node's library in a scratch instance, never objects travelling
between the nodes — which is the only reason to run lolor in a multi-master
cluster.

So the cases here are this tool's own, and they ask the opposite question:
given a cluster that is already cross-wired and already serving, does it work?
**Nothing is created, initialised or torn down** — no instance, no node, no
subscription, no role, no database, no change to `pg_hba`. The only objects
that appear are a schema of the suite's own (`spock_regress`, `lolor_regress`,
`snowflake_regress`) and what it needs inside, dropped again by the last case.

| spock case | asks |
|---|---|
| `01_extension` | Spock and dblink installed, version consistent, entry points present |
| `02_nodes` | every node agrees on the membership, and every peer knows us |
| `03_subscriptions` | every subscription is replicating, on every node |
| `04_slots` | each node's outbound slots are active and not hoarding WAL |
| `05_ddl_replication` | `replicate_ddl` reaches every peer |
| `06_dml` | insert, update and delete each reach every peer |
| `07_bidirectional` | a write on a peer comes back to us |
| `08_cleanup` | the schema is gone again, everywhere |

| lolor case | asks |
|---|---|
| `01_extension` | lolor created, preloaded, `lolor.node` in 1..15, the `lo_*` functions swapped, storage tables present |
| `02_node_identity` | every node's `lolor.node` is distinct and valid; lolor's tables are in a replication set on every node |
| `03_replication` | a large object created here carries this node's id, lands in lolor's tables not the catalog, and reaches, updates on, and unlinks from every peer — read through each peer's own `lo_get` |
| `04_cleanup` | any object the suite left is unlinked everywhere and the schema is gone |

| snowflake case | asks |
|---|---|
| `01_extension` | snowflake created, `snowflake.node` in 1..1023, an id minted here carries this node's id and the time |
| `02_node_identity` | every node's `snowflake.node` is distinct and valid, and every peer mints as itself |
| `03_concurrent_ids` | a thousand rows inserted on every node at once all reach every node, with no id shared |
| `04_cleanup` | the schema is gone again, everywhere |

Snowflake's own two-node harness (`test/runner.py`) is not used: it quits when
the cluster's ports are in use, needs the pgEdge CLI, and its cases exit 0 even
when they fail. A suite that reports no results at all is `FAILED`, whatever it
exited with.

Three decisions make that work against a live cluster, and they are
implemented once, in `InTreeSuite`:

* **Peers are found through `spock.node_interface`**, where the deployment
  registered them and where Spock's own procedures read them. Nothing is passed
  in, so a wrong DSN there is itself a fault — and `02_nodes` is the first case
  to trip over it.
* **Peers are read through dblink in one session**, not by reconnecting, so
  nothing depends on psql's handling of a conninfo in a variable and nothing
  needs a password the suite does not already have.
* **Output is values only** (`psql -A -t`), and every case prints fixed
  `name|true` lines. Detail naming a node is printed *only when that node is
  wrong*, so a healthy cluster matches a fixed expected file and a broken one
  produces a diff that says which node and why.

Each case waits for replication rather than assuming it, with its own timeout
(180s, `--test-timeout` to change it). A case that exceeds it is that case's
failure: the ones already run keep their results and the rest are still tried.

```bash
./pg_deploy_cluster.sh --health_check spock
./pg_deploy_cluster.sh --health_check spock --tests 01_extension,02_nodes
```

```
spock: 8 case(s) on n1 as postgres, 180s each
  [1/8] 01_extension                 ok
  [2/8] 02_nodes                     ok
  [3/8] 03_subscriptions             FAILED — local_all_replicating|false
```

### ace: the binary doing its job

ACE's own test suite starts a three-node cluster in containers and says
nothing about the one you deployed. What does is ACE itself, so the `ace`
check runs the installed binary's `spock-diff`, `schema-diff public` and
`repset-diff default` against the Spock nodes. It writes a `pg_service.conf`
in ACE's shape (`[cluster]` plus one `[cluster.node]` per node) and an
`ace.yaml` into its own workspace, named through `ACE_PGSERVICEFILE`, so the
operator's service file is untouched. Standbys are left out: a standby holds
the same data as its leader, and comparing the two is comparing a node with
itself. A check fails on a non-zero exit *or* on ACE's own words — `TABLES DO
NOT MATCH`, `Found N differences` — and the JSON reports ACE writes are kept.

`ace-integration` is the upstream Go suite, for when ACE itself is what you
are validating. It needs Go and a running Docker daemon, takes twenty to
forty-five minutes, and runs only when named — `all` never includes it, and
the report says in so many words that it ran against containers it started.

### failover: a scope is failed over and handed back

Every other check takes the cluster as it stands. `--health_check failover`
changes it: it stops Patroni on the leader of a scope that has a standby,
waits for the standby to be promoted, checks what the promotion left behind,
restarts the old leader, and then switches the scope back to its Spock node
with `patronictl switchover`, so the cluster ends in the shape it began. It
runs only when named, never as part of `all`: the scope has no leader for
the seconds a promotion takes, and a run of `all` must not do that unasked.

```bash
./pg_deploy_cluster.sh --health_check failover
./pg_deploy_cluster.sh --health_check failover --node n2        # fail n2's scope over instead
./pg_deploy_cluster.sh --health_check failover --tests 01_standby_slots
```

The scope exercised is the one of the node the check runs on (`--node`) if
that node has a standby, else the first Spock node that has one. A cluster
with no standby is skipped with the `add-standby` command that adds one.

A spock60 cluster on PostgreSQL 17 or later deployed before this tool set
`sync_replication_slots` fails the first case with `0 of N spk_* slots` and
names the fix. It goes through the DCS, so one command reaches every member
of the scope, and the slotsync worker starts on the standby at the next
reload with no restart:

```bash
./pg_cluster_ctl.sh db guc-set sync_replication_slots on --node n1
```

| failover case | asks |
|---|---|
| `01_standby_slots` | before anything is stopped: does the standby carry a copy of every `spk_*` slot the peers connect to, and is each copy permanent? Spock keeps those copies for this moment; a temporary copy is dropped at promotion and the peers loop on "replication slot does not exist" afterwards, so the state is reported here, with the count and how many are temporary, rather than discovered as a mystery after the failover |
| `02_unplanned_failover` | 100 rows are written and confirmed on every peer; Patroni is stopped on the leader; the standby must be promoted and accept writes; it must have the `spk_*` slots (if not, the case stops here — pointing the peers at it would only produce the loop); the old leader is started again and must rejoin as a replica, before anything is written, since a strict synchronous scope holds every commit until a standby streams; then the peers must replicate from the new primary; the 100 rows must be there; 20 rows written on it must reach every peer and 10 written on each peer must come back |
| `03_switchover_back` | the planned path, with the same checks, switching to the Spock node's own member so the scope is restored — or to the standby and back, when nothing failed over before it |
| `04_cleanup` | the suite's schema is gone again on every peer |

How the peers are retargeted depends on the cluster. With automatic failover
repair on (`auto-repair on`), the `on_role_change` callback on the promoted
member does it and the suite only waits, reporting
`peers_retargeted_by_callback|true` and how long it took. With it off, the
suite retargets them itself through the same interface naming the callback
uses, and reports `peers_retargeted_by_hand`. A callback that has not done
it within half the timeout is reported as `peers_retargeted_by_callback|false`
and the suite repairs by hand so the remaining checks can still be asked.

Two refusals protect the cluster. A leader whose standby is not streaming is
left alone, with `nothing was stopped` in the verdict: taking it down would
leave the scope with no leader. And whatever a case finds after the stop,
the old leader is started again before the case ends, so the scope is never
left a member short. Each wait — promotion, rejoin, a row arriving — is
bounded by `--test-timeout` (300s); a failover that takes longer is the
finding.

```
failover: 4 scenario(s) on scope pgedge-n1, 300s per wait
  stopping Patroni on n1; expecting n1s1 to be promoted
  [1/4] 01_standby_slots             ok
  [2/4] 02_unplanned_failover        FAILED — n1s1 has 0 spk_* slot(s) after promotion, 2 needed — the standby's copies did not survive
  [3/4] 03_switchover_back           ok
  [4/4] 04_cleanup                   ok
```

Each check's line is in the suite's output in the run log, as
`name|true` or `name|false` with the figure that decided it.

### Skips

A suite that cannot run here is **skipped with the reason**, not failed, and
the reason names the fix where there is one:

```
ace    installed  SKIPPED  needs the ace binary (pgedge-ace, or --pg-extensions pgedge-ace:source)
lolor  in-tree    SKIPPED  needs the lolor extension in postgres on n1
```

`--install-requirements` installs what this tool can name — the `-devel`
package a PGXS suite needs. Go and a Docker daemon are a larger decision and
are left to you.

A run where every suite skipped reports `nothing ran` rather than `succeeded`.
Nothing failing is not the same as something passing.

---
spock      v5.0.5     PASSED   23/23 passed
lolor      v1.2.3     FAILED   1/1 passed, 1 failed
snowflake  in-tree    SKIPPED  needs the snowflake extension in postgres on n1
ace        main       SKIPPED  needs a running Docker daemon (docker info failed)
```

### What each suite actually tests

This differs per component and changes how a result should be read.

| component | suite | runs against |
|---|---|---|
| spock | `tests/regress/sql` driven with psql | **the deployed cluster**, in scratch databases |
| lolor | `sql/` + `expected/` via the same | **the deployed cluster** |
| snowflake | cases in `aspects/health_check/suites/snowflake/`, via psql + dblink | **the deployed cluster** |
| ace | `tests/integration/*.go` via `go test` | **its own containers** |

### spock: written for a cluster that is already running

Upstream's `tests/regress` cannot be used against a deployed cluster, and the
reason is worth recording. Those cases build the thing they test: `init.sql`
creates the nodes and the subscription, after creating passwordless roles
`super` and `nonsuper` that only authenticate under the `trust` pg_hba upstream
ships for its throwaway instance. Against a real cluster every Spock connection
as `super` fails, `init` fails, and the thirty-eight cases after it fail with
it. Making them pass would mean lowering a running cluster's authentication and
leaving a superuser behind.

So the cases in `aspects/health_check/suites/spock/` are this tool's own, and they ask
the opposite question: given a cluster that is already cross-wired and already
serving, does replication work? **Nothing is created, initialised or torn
down** — no instance, no node, no subscription, no role, no database, no change
to `pg_hba`. The only objects that appear are a `spock_regress` schema and one
table in it, dropped again by the last case.

| case | asks |
|---|---|
| `01_extension` | Spock and dblink installed, version consistent, entry points present |
| `02_nodes` | every node agrees on the membership, and every peer knows us |
| `03_subscriptions` | every subscription is replicating, on every node |
| `04_slots` | each node's outbound slots are active and not hoarding WAL |
| `05_ddl_replication` | `replicate_ddl` reaches every peer |
| `06_dml` | insert, update and delete each reach every peer |
| `07_bidirectional` | a write on a peer comes back to us |
| `08_cleanup` | the schema is gone again, everywhere |

Three decisions make that work against a live cluster:

* **Peers are found through `spock.node_interface`**, where the deployment
  registered them and where Spock's own procedures read them. Nothing is passed
  in, so a wrong DSN there is itself a fault — and `02_nodes` is the first case
  to trip over it.
* **Peers are read through dblink in one session**, not by reconnecting, so
  nothing depends on psql's handling of a conninfo in a variable and nothing
  needs a password the suite does not already have.
* **Output is values only** (`psql -A -t`), and every case prints fixed
  `name|true` lines. Detail naming a node is printed *only when that node is
  wrong*, so a healthy cluster matches a fixed expected file and a broken one
  produces a diff that says which node and why.

Each case waits for replication rather than assuming it, with its own timeout
(180s, `--test-timeout` to change it). A case that exceeds it is that case's
failure: the ones already run keep their results and the rest are still tried.

```bash
./pg_deploy_cluster.sh --health_check spock
./pg_deploy_cluster.sh --health_check spock --tests 01_extension,02_nodes
```

```
spock: 8 case(s) on n1 as postgres, 180s each
  [1/8] 01_extension                 ok
  [2/8] 02_nodes                     ok
  [3/8] 03_subscriptions             FAILED — local_all_replicating|false
```

lolor, snowflake and ace still run their upstream suites; only spock has cases
of its own.

A suite that cannot run here is **skipped with the reason**, not failed, and
the reason names the fix where there is one:

```
spock  v5_STABLE  SKIPPED  needs pg_config --pgxs, from pgedge-postgresql17-devel
                           — --install-requirements installs it
```

`pg_regress` ships with the server's development files, so a packaged host can
have `psql` and the server and still not have it. `--install-requirements`
installs that package and re-probes:

```bash
./pg_deploy_cluster.sh --health_check spock --install-requirements
```

It stops at packages this tool can name. Go and a Docker daemon — what ACE
needs — are a larger decision than a `-devel` package and are left to you.

The other skips have no automatic fix: an extension that was never created has
nothing to test, and Docker installed but not running fails deep inside
testcontainers with an error that never mentions the daemon.

A run where every suite skipped reports `nothing ran` rather than `succeeded`.
Nothing failing is not the same as something passing.

---

## Tests

[![Regression](https://github.com/zaidshabbir25/postgres-cluster-deployment/actions/workflows/regression.yml/badge.svg)](https://github.com/zaidshabbir25/postgres-cluster-deployment/actions/workflows/regression.yml)

```bash
pip install -r requirements-dev.txt
pytest
```

Around 230 unit tests, two seconds, no machine touched: every module reaches
hosts through an executor, so a recording stand-in for it drives the whole
deployment and the tests assert on the commands that would have run. The shell
script is covered too — `tests/test_deploy_script.py` runs it with its `exec`
hand-offs stubbed, checking each prompt against the `deployment.cli` command
line it produces. See [tests/README.md](tests/README.md).

Every pull request runs the same suite on Python 3.9 (what Rocky 9 ships) and
3.12, checks the shell scripts parse and are intact, and imports every module —
see [.github/workflows/regression.yml](.github/workflows/regression.yml).

---

## Operating a deployed cluster

Deployment is `pg_deploy_cluster.sh`; everything afterwards is
`pg_cluster_ctl.sh`. It covers the same ground as the (now deprecated)
[pgEdge CLI](https://github.com/pgEdge/cli), reimplemented against
native-package clusters — see [pgEdge CLI parity](#pgedge-cli-parity) for the
command-by-command mapping.

```bash
./pg_cluster_ctl.sh --help              # the whole tree
./pg_cluster_ctl.sh <group> --help      # one group's commands
```

Add `--cluster NAME` to target a specific cluster (the most recently deployed
one is the default) and `--json` to any read-only command for machine output.

### node — membership and access

```bash
./pg_cluster_ctl.sh node list
./pg_cluster_ctl.sh node add --host node-d          # a new multi-master peer
./pg_cluster_ctl.sh node remove n3 --wipe-data       # un-wire a multi-master peer
./pg_cluster_ctl.sh node remove n1s1                # drop a standby from its scope
./pg_cluster_ctl.sh node command 'df -h /var' --on all
./pg_cluster_ctl.sh node command 'SELECT count(*) FROM orders' --sql --compare
./pg_cluster_ctl.sh node ssh n2                     # interactive shell
./pg_cluster_ctl.sh node psql n1                    # interactive psql
```

`node add` grows the mesh: the new node bootstraps into its own Patroni scope,
every existing node's `pg_hba` and `.pgpass` learn about it, and zodan's
`add_node` cross-wires it to all peers. Its schema and data arrive through the
source-to-new subscription, which zodan creates with `synchronize_structure` and
`synchronize_data` both true — no backup infrastructure involved. That differs
from the pgEdge CLI, which restored the new node from a pgBackRest physical
backup: logical sync needs nothing extra but is slower on a large dataset.

`node remove` takes a node out of a cluster that stays up. For a Spock node it
runs zodremove's `spock.remove_node` — the inverse of the `add_node` that wired
it in — on the node being removed, which unwinds the mesh in the order that
leaves nothing behind: subscriptions, which take their replication slots with
them, then replication sets, then the registration on every peer. Dropping only
one side of a subscription pair leaves an orphaned slot retaining WAL forever,
so afterwards it checks each surviving peer and refuses to call the removal done
while anything still references the node. It waits for the node's outbound
replication to drain first, so writes made on it are not lost; `--force`
overrides that, and falls back to dropping subscriptions by hand if zodremove
cannot run at all.

For a standby it is a different operation with a different hazard: no Spock
state changes, but a scope told to wait for one synchronous standby, whose only
standby is then stopped, blocks every write. So the scope's synchronous
requirement is lowered *before* the standby goes, and the permanent replication
slot its leader was holding is released afterwards — left behind, that slot
retains WAL for a node that is never coming back. A standby Patroni has promoted
is refused rather than stopped: it is the node taking writes, and stopping it is
an outage.

`node command --compare` groups nodes by identical output, which turns "run this
on six nodes" into a one-line answer when they agree and an obvious split when
they do not.

### spock — replication sets, subscriptions, DDL

```bash
./pg_cluster_ctl.sh spock sub-show-status            # across every node
./pg_cluster_ctl.sh spock lag
./pg_cluster_ctl.sh spock no-primary-key             # see the warning below
./pg_cluster_ctl.sh spock replication-begin          # add all tables to a repset
./pg_cluster_ctl.sh spock repset-add-table default public.orders
./pg_cluster_ctl.sh spock sub-resync-table sub_n1_n2 public.orders --truncate
./pg_cluster_ctl.sh spock replicate-ddl 'ALTER TABLE orders ADD COLUMN note text'
./pg_cluster_ctl.sh spock sequence-convert           # to Snowflake sequences
./pg_cluster_ctl.sh spock version                    # loaded / created / available, per node
./pg_cluster_ctl.sh spock rebuild --ref pull/626/head   # see below
```

> **Tables without a primary key.** Spock replicates `INSERT` for them but
> silently drops `UPDATE` and `DELETE` — there is no stable key to identify the
> row. This is the most common cause of a cluster that looks healthy and quietly
> diverges. `spock no-primary-key` lists them and exits non-zero, so it works as
> a CI gate.

> **Sequences.** Plain PostgreSQL sequences hand out the same values on every
> node, so a multi-master cluster generates colliding keys. `sequence-convert`
> moves them to Snowflake sequences, which embed a node id. Without
> `--sequence` it converts every sequence in `public` that a column default
> uses. Identity columns are named and left alone: converting one is rejected by
> the other nodes and stops replication.

### db — databases, settings, read-only mode

```bash
./pg_cluster_ctl.sh db list
./pg_cluster_ctl.sh db tables                       # with PK status and sizes
./pg_cluster_ctl.sh db guc-show --pattern 'spock%'
./pg_cluster_ctl.sh db guc-set max_connections 200
./pg_cluster_ctl.sh db set-readonly on --all-nodes
./pg_cluster_ctl.sh db test-io                      # fio on the data directory
```

`guc-set` goes through `patronictl edit-config` by default, because Patroni
renders `postgresql.conf` from the DCS — an `ALTER SYSTEM` setting is reverted at
the next reload. Going through the DCS also applies the value to every member of
the scope, which is almost always what was meant. `--local-only` does it the
other way and says so.

Read-only mode is how you drain a node before maintenance without detaching it:
it keeps applying incoming replication (the apply worker is not subject to the
GUC) while refusing new local writes.

### service — Patroni, PostgreSQL and etcd

```bash
./pg_cluster_ctl.sh service status
./pg_cluster_ctl.sh service restart --node n1 --component postgres
./pg_cluster_ctl.sh service switchover --node n1
./pg_cluster_ctl.sh service logs --node n1 --lines 100
./pg_cluster_ctl.sh service reinit n1s1
```

You cannot stop PostgreSQL directly on a Patroni-managed node — Patroni owns the
postmaster and would treat it as a crash, restarting it or failing over. So
`--component postgres` routes restarts and reloads through `patronictl`, and
stopping postgres directly is refused with an explanation rather than attempted.

**Patroni owns `postgresql.conf` too.** It regenerates the file from the DCS
and its own YAML at every start, restart and reload — the file's own header
says so — so a setting typed into it by hand is one restart away from
vanishing. `service restart` and `service reload` therefore look first: any
setting in the file that is in neither the DCS nor the node's YAML, and that
Patroni does not write of its own accord, is moved into the scope's DCS
before Patroni touches the file. It survives, and the scope's standbys get it
as well. The result says what was kept:

```
OK n1/postgres: PostgreSQL restarted on n1 — kept 2 setting(s) from
postgresql.conf by moving them into the DCS for scope pgedge-n1:
shared_buffers, work_mem
```

If they cannot be moved (the DCS is unreachable, say), the restart does not
happen — losing them silently is the one outcome that must not. To let
Patroni drop them on purpose, pass `--discard-local-settings`.

The place to put a setting in the first place is the DCS:

```bash
./pg_cluster_ctl.sh db guc-set work_mem 64MB            # one scope
./pg_cluster_ctl.sh db guc-set work_mem 64MB --all-nodes
```

Moving a leader to its standby, testing an unplanned failure, and getting the
old machine back afterwards are written up in
[doc/failover_switchover.md](doc/failover_switchover.md) — including the
retargeting step Spock needs after any failover.

That step can run on its own. `service auto-repair --on` (or
`--auto-repair-failover` at deploy time) installs a Patroni `on_role_change`
callback on every member, so a promoted standby points the Spock peers at
itself instead of waiting for someone to run `--repair-failover`. It is off by
default, because it is a cluster-wide action triggered by one node's
promotion.

### package — the CLI's `um`, over dnf and apt

```bash
./pg_cluster_ctl.sh package list                    # per host, drift flagged
./pg_cluster_ctl.sh package upgrade
./pg_cluster_ctl.sh package install pgedge-snowflake_17
```

`package list` exits non-zero when versions differ between hosts. A cluster
where one node runs a different Spock build can fail in ways no single-node test
reproduces, so that is worth catching. `upgrade` installs the packages and then
tells you the restart is still outstanding — it does not restart anything behind
your back.

### app — workloads to exercise replication

```bash
./pg_cluster_ctl.sh app install --app pgbench --scale 10
./pg_cluster_ctl.sh app run --node n1 --clients 8 --duration 60
./pg_cluster_ctl.sh app counts                      # row counts per node
./pg_cluster_ctl.sh app concurrent-index public.orders customer_id
```

Only the first node is seeded; the others receive the data through replication,
which is a genuine end-to-end test that replication works. `pgbench_history` has
no primary key of its own, so a primary key is added after initialisation —
without it a pgbench run against a multi-master cluster diverges and the cause
is very hard to see. Only the workload's own tables are added to the `default`
replication set; other tables in `public` are left as they are.

`CREATE INDEX CONCURRENTLY` cannot run in a transaction, so Spock cannot
replicate it; `concurrent-index` issues it on every node directly.

### diff — do the nodes actually agree?

```bash
./pg_cluster_ctl.sh diff spock                      # replication metadata
./pg_cluster_ctl.sh diff repset                     # repset membership
./pg_cluster_ctl.sh diff schema                     # columns, indexes, constraints
./pg_cluster_ctl.sh diff table public.orders        # the data itself
./pg_cluster_ctl.sh diff all
./pg_cluster_ctl.sh diff repair public.orders --source n1
```

All four exit non-zero when they find a difference, so they work directly as CI
gates or monitoring checks.

`diff table` does not stream tables to the control machine. Each node hashes its
own rows into buckets keyed off the primary key, and only the bucket digests
cross the network — so comparing a 100M-row table costs a few dozen integers per
node. Buckets that disagree are then drilled into to name the individual keys:

```
Row counts:
  n1           1200
  n2           1201

  n2 only_on_node: 9999
  n2 different_values: 1001

2 finding(s):
  - n2: 1 of 64 buckets differ from n1 (1201 rows vs 1200)
  - n2: rows only on n1: 0, only on n2: 1, same key but different values: 1
```

A full-table hash would be simpler but can only answer "same or not" — it cannot
tell you which rows, which is the answer you actually need. The drill-down
takes two more scans per node however many buckets differ: one splits them into
groups of about a hundred rows, the next reads the groups that disagree. It
stops at 100,000 rows read per node and says so when it does, rather than
passing the list off as complete.

Table names are taken as the catalog has them: `public.Orders` is the table
`"Orders"`. `diff schema` compares columns (with their full type, default and
nullability), indexes, constraints and functions, leaving out functions that
belong to an extension.

`diff repair` resyncs a table through Spock's own `sub_resync_table`, so the copy
goes over the existing subscription rather than a side channel. It **overwrites**
the target nodes' copy, and asks for confirmation before doing so. In a
multi-master cluster there is no authoritative node, so you choose the source.
With `--no-truncate` it merges instead: a diff names the rows that are missing
or different on the target, and only those are written from the source, over
dblink and in Spock's repair mode so the writes do not travel on round the
mesh. Rows the target alone holds survive. (Spock's own resync without a
truncate is not a merge — it COPYs into the non-empty table and fails on the
first duplicate key — so the tool does the merge itself.) A target that already
agrees is left alone and says so.

## Dashboard

```bash
./pg_dashboard.sh                              # http://127.0.0.1:8080
./pg_dashboard.sh --port 9000 --interval 10 --cluster demo
```

Shows every node's Patroni role, whether it accepts writes, its Spock
subscription count, replication slots and retained WAL, plus etcd health and
per-host load, memory and disk.

Health collection walks every host over SSH, which takes seconds — far too slow
for a request. A background poller refreshes on the interval and the web layer
only ever serves the cached snapshot, so a browser refresh never blocks on SSH
and ten open tabs cost the same as one. A collection that fails after a good one
shows the last known state and says the refresh is failing, rather than blanking
the page.

> **No authentication.** Binding to `0.0.0.0` exposes your cluster topology and
> health to anyone who can reach the port. Leave it on localhost and use an SSH
> tunnel, or put it behind something that authenticates.

---

## PostgreSQL server logs

Every node writes its own server log under its data directory:

```
/var/lib/pgedge/n1/log/postgresql-Mon.log
/var/lib/pgedge/n2/log/postgresql-Mon.log
```

`log_directory` is deliberately relative, which PostgreSQL resolves against the
data directory — so two nodes sharing a host keep separate logs instead of
interleaving into one file. The `%a` filename with `log_truncate_on_rotation`
and a one-day rotation gives the classic seven-day cycle, `postgresql-Mon.log`
through `postgresql-Sun.log`, each overwritten when its day comes round again.
No cron, no logrotate, and no unbounded growth.

New clusters get this from their bootstrap block. For a cluster deployed
before — which reports every logging setting as `source = default` and
`logging_collector = off`, because Patroni never set them:

```bash
./pg_cluster_ctl.sh ... # or:
python3 -m deployment.cli logging --cluster pgedge --restart
```

Two things make that more than writing a config file. Patroni renders
`postgresql.conf` itself, so the settings go into the DCS through one
`patronictl edit-config` **per scope** — a leader and its standbys are
configured together. And `logging_collector` is read only at server startup:
everything else takes a reload, but until each node restarts it is configured
to collect logs and still will not. Without `--restart` the command says
exactly which nodes are waiting and prints the command for each; with it, they
are restarted one at a time so the cluster keeps serving.

`--set name=value` overrides a single setting, for example
`--set log_min_messages=info`.

---

## Reports and logs

Every run writes `reports/runs/<run-id>/`:

| File | Contents |
|---|---|
| `report.html` | Self-contained page — no CDN, opens from a `file://` URL |
| `report.json` | The same data, for CI to assert on |
| `summary.txt` | The terminal recap, for when the run has scrolled away |

`reports/index.html` lists every run, newest first, and rebuilds itself — a
history of deployments accumulates with nobody maintaining it.

Logs live in `logs/<run-id>/`: `deploy.log` is the full transcript,
`<node>.log` is every command and its output for that node (this is where
zodan's very verbose cross-wiring output goes), and `steps.json` is the step
timeline, written incrementally so a run that dies still leaves a usable record.

Values that arrive from remote hosts — node names, package versions, command
output — are HTML-escaped, so nothing a host emits can inject markup into a page
you open. Passwords and SSH key paths are never written to a report, a state
file, or the dashboard API.

---

## Operational notes

### After a Patroni failover, retarget the peers

This is the one manual step, and it is inherent to combining Spock with Patroni
rather than a gap in the tooling.

When Patroni promotes `n1s1`, the Spock node identity `n1` stays the same but it
now answers on a **different address and port**. `n1`'s peers still hold the DSN
they were given at cross-wire time, so they keep replicating from an address
that is now a read-only replica. Spock has no VIP concept, so somebody has to
move them:

```bash
./pg_cluster_status.sh --cluster demo --repair-failover n1
```

That disables each peer's subscription to `n1`, adds an interface pointing at the
promoted address, switches the subscription to it and re-enables it. The status
output and the dashboard both flag the condition when they see a Spock node
reporting a non-leader Patroni role, so you are told before you have to go
looking.

The repair asks each peer where its subscription actually points rather than
assuming from where the leader is. A scope that failed over and was then
switched back has `n1` leading again while every peer still names `n1s1`;
the same command moves them home, and says "nothing to do" only when every
peer already points at the leader.

**Switching back needs the slot copies first.** Spock keeps a copy of each
`spk_*` slot on the standby so that a promotion has something for the peers
to connect to. A member that has just rejoined its scope has no copies yet —
the worker's first pass comes a minute or so after it starts streaming. A
switchover to it in that window promotes a member with no slots, and the
member it demotes then drops its own copies as surplus: the scope's whole
outbound replication is gone, and only recreating the slots by hand brings
it back. `service switchover` therefore refuses a candidate that does not
carry a permanent copy of every slot, naming how many it has; `--force`
overrides, and the failover health check waits for the copies before each
of its switchovers.

### Version pins

`configuration/config<major>.env` records the versions a deployment expects.
These are reference points, not gates — the deployment installs whatever the
selected channel offers and records the result, so a report can answer "was this
run the same as last week's?". Change what gets installed with `--channel` or a
source build, not by editing a pin.

### output_plugin_libraries

PostgreSQL 16.15 / 17.11 / 18.5 / 19.0beta3 began requiring logical decoding
output plugins to be allow-listed before the server will load them. Spock's
`spock_output` is not in the default list, so on those releases every
cross-wired subscription fails until the GUC is set — and *older* point releases
refuse to start when it is present. The GUC is therefore gated on the server's
actual version, never applied unconditionally.

---

## Troubleshooting

**`sudo: a password is required`** — the inventory user needs passwordless sudo.
Every command runs through `sudo -n`.

**A node never becomes leader** — read `logs/<run-id>/<node>.log`, then
`journalctl -u patroni-<node>` on the host. The usual cause on a redeploy is
stale DCS state from a previous cluster with the same scope name; `--clean`
clears it.

**etcd has no quorum** — members must reach each other on 2380 and clients on
2379. Check the security group or firewall between hosts.

**Cross-wiring reports less than 100%** — the full zodan output is in
`logs/<run-id>/<node>.log`. A common cause is `dblink` missing, which means the
`contrib` package did not install.

**`Could not get lock /var/lib/dpkg/lock`** — handled: background apt timers are
stopped and the locks waited out during prerequisites. If it still appears,
something outside the deployment is holding dpkg.

---

## License

[The PostgreSQL License](LICENSE). 
