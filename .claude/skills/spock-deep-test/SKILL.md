---
name: spock-deep-test
description: |
  Test Spock multi-master replication of the cluster this repository has
  deployed, in depth and from the laptop: DDL and DML in every direction,
  the conflict cases (update/update, insert/insert, update/delete,
  delete/delete) and their resolution, delta-apply counters, Snowflake
  sequences, no-primary-key and partitioned tables, apply-side exceptions
  and recovery, a peer down while the others write, concurrent pgbench on
  every node, replication-set filtering, repair mode, read-only mode,
  table resync, the monitoring views (lag_tracker, node/subscription
  status and stats, events), skipping and discarding a stuck transaction,
  the node, replication-set and subscription management functions, and a
  full restore. Use when asked to test, exercise,
  stress or find bugs in Spock, replication, MMR, conflicts, DDL
  replication or the mesh on the running cluster or "my cluster". It
  stops a peer briefly and writes conflicting rows on purpose. Do not run
  it together with failover-deep-test, or on a production cluster.
---

# Spock multi-master, in depth, on the deployed cluster

Input: optional cluster name (default: the most recently deployed), optional
list of scenarios to skip or focus on.

Goal: find out whether this mesh really converges, in every direction and
under the conditions that break multi-master systems: concurrent writes to
the same row, DDL from a node that is not the one the operator is looking
at, a peer that is down while the others write, an apply error on one side.
Every oddity goes into one of three bins: a bug in Spock, a bug in this
tool, or a limitation of the topology. The cluster is the harness; drop
what you create and leave every subscription replicating.

Everything runs through this repository's scripts. Never `pg_ctl`, never
`systemctl`, never `spock rebuild`, never an edit to a config file by hand.
Do not edit any file in the repository while testing; findings go in the
report. Do not run this while `failover-deep-test` or `--health_check
failover` is running: both change the cluster.

## 0. Read the plan before touching anything

`configuration/clusters/<name>.json` holds the plan. Write down, in node
names only:

- the Spock nodes (`role: spock`) and their standbys. Standbys replicate
  physically and take no part here except as something that must stay
  streaming while you work; writes go to Spock nodes only.
- the subscriptions: every Spock node holds `sub_<provider>_<self>` for
  each peer, so N nodes carry N×(N−1) subscriptions. Confirm the count
  with `spock sub-list`.
- `pg_extensions` (lolor, snowflake): scenarios 6 and 13 run only when the
  extension is installed.
- `spock_major` and the PostgreSQL version per node. A mixed-version
  cluster is a feature of the test; note which node runs what, since
  behaviour that differs by node often differs by version.
- `synchronous_mode_strict`: a scope whose standby is down refuses writes.
  Nothing here stops a standby, but if a write hangs, check that first.

Model to keep in mind: Spock is asynchronous logical replication in both
directions between every pair of nodes. Each write is applied on the peers
by an apply worker, with the row's commit timestamp deciding conflicts
(last update wins) unless a column uses delta-apply. DDL replicates only
through `spock.replicate_ddl` or, when `spock.enable_ddl_replication` is
on, automatically. A table replicates only once it is in a replication set;
tables without a primary key go to `default_insert_only` and only their
INSERTs replicate. The in-tree `spock` suite under
`aspects/health_check/suites/spock/sql/` already covers the basics (extension,
nodes, subscriptions, slots, one DDL, one DML, one bidirectional case); this
skill starts where it stops.

## 1. The tools

Activate the virtualenv first (`source venv/bin/activate`).

- `./pg_cluster_status.sh [--json]`: health, slots, lag.
- `./pg_cluster_ctl.sh node command '<SQL>' --sql --on n1,n2,n3` (also
  `--compare`, which diffs the output across nodes, and `--on all`;
  without `--sql` it is a shell command on the host). One statement per
  command where a function refuses a transaction block.
- `./pg_cluster_ctl.sh spock node-list | sub-list | repset-list |
  repset-list-tables | sub-show-status | sub-show-table | lag | version |
  sequences | no-primary-key | repset-create | repset-drop |
  repset-add-table | repset-remove-table | sub-add-repset |
  sub-remove-repset | sub-enable | sub-disable | sub-wait-for-sync |
  sub-resync-table | replicate-ddl | sequence-convert` (`--help` on each).
- `./pg_cluster_ctl.sh db guc-show --pattern 'spock%'`, `db guc-set`,
  `db guc-reset`, `db set-readonly on|off --node X`, `db tables`.
- `./pg_cluster_ctl.sh app install --app pgbench --scale 5`, `app run`,
  `app counts`, `app concurrent-index`, `app remove`.
- `./pg_cluster_ctl.sh diff all | table <schema.table> | repair <table>
  --source <node>`.
- `./pg_cluster_ctl.sh service stop | start | restart --node X
  --component patroni|postgres`, `service logs --node X --component
  postgres --lines N`.
- `./pg_deploy_cluster.sh --health_check spock` runs the in-tree basics;
  worth one run at the start and one at the end.
- SQL worth repeating: `SELECT * FROM spock.sub_show_status()`;
  `SELECT * FROM spock.tables` (which repset holds which table);
  `SELECT * FROM spock.resolutions ORDER BY id DESC LIMIT 20` (conflict
  decisions; the name of the conflict table and the exception log,
  `spock.exception_log`, vary a little by version, so `\dt spock.*` first);
  `SHOW spock.conflict_resolution`, `SHOW spock.enable_ddl_replication`,
  `SHOW spock.include_ddl_repset`, `SHOW spock.exception_behaviour`,
  `SHOW track_commit_timestamp`; `SELECT pg_current_wal_lsn()`;
  `SELECT slot_name, active, pg_wal_lsn_diff(pg_current_wal_lsn(),
  confirmed_flush_lsn) AS behind FROM pg_replication_slots`.
- Monitoring views (Spock's own, in the `spock` schema, current database; a
  view that is missing means an older Spock — note the version, do not fail
  the run): `SELECT * FROM spock.node_status` (one row:
  `subscriptions_enabled` vs `subscriptions_replicating`,
  `workers_restart_pending`, `apply_paused`, `readonly_mode`,
  `extension_update_pending`, `pending_exceptions`, `max_retained_wal_bytes`,
  `max_replication_lag`, `last_error_event_time`); `SELECT * FROM
  spock.subscription_status` (per subscription: `status` —
  replicating/initializing/starting/down/disabled — `worker_status`,
  `replication_lag`/`replication_lag_bytes`, `skip_lsn`,
  `in_exception_handling`, `pending_exception_lsn`, `last_error_message`,
  `time_since_last_message`); `SELECT * FROM spock.subscription_stats`
  (counters that survive worker restarts: `xacts_applied`, `xacts_skipped`,
  `xacts_discarded`, `apply_errors`, `n_conflict`, `n_dca`, `worker_failures`);
  `SELECT * FROM spock.lag_tracker` (one row per provider/subscriber pair:
  `replication_lag_bytes`, `replication_lag`, `commit_timestamp`,
  `received_lsn` — updates only when data arrives, so during an outage read
  `time_since_last_message` from `subscription_status` instead); `SELECT *
  FROM spock.slot_status` (on the PROVIDER: `active`, `state`,
  `retained_wal_bytes`, `pending_wal_bytes`, `replay_lag`, `wal_status`,
  `catalog_xmin_age`); `SELECT * FROM spock.worker_status` (`worker_type`,
  `worker_status`, `wait_event`, `blocked_by_pids`, `blocking_query`);
  `SELECT * FROM spock.system_status` (host: disk free, load, connections,
  archiver); `SELECT * FROM spock.settings` (the replication GUCs with source
  and restart-pending); `SELECT * FROM spock.events ORDER BY event_id DESC
  LIMIT 20` (ring buffer: node/subscription/worker/sync/slot lifecycle,
  `transaction_skipped` and `transaction_discarded`, with `severity`);
  `SELECT * FROM spock.node_report()` and `spock.node_report(200)` (the whole
  picture as text). `spock.reset_subscription_stats()` and
  `spock.reset_events()` are superuser-only.
- Management functions worth calling directly (signatures and defaults live
  in spock's `docs/spock_functions/`): `spock.node_info()`,
  `spock_version()`, `spock_version_num()`, `spock_max_proto_version()` /
  `spock_min_proto_version()` (these four are in the public schema, no
  `spock.` prefix); `spock.node_alter(location, country, info_patch)`,
  `spock.node_refresh_info()`, `spock.node_add_interface(node, name, dsn)` /
  `spock.node_drop_interface(node, name)`; `spock.sub_alter_skiplsn(sub,
  lsn)` (sets `sub_skip_lsn` to skip a stuck transaction),
  `spock.sub_alter_sync(sub, truncate)`, `spock.sub_alter_interface(sub,
  interface)`, `spock.table_wait_for_sync(sub, table)`,
  `spock.wait_slot_confirm_lsn(NULL, NULL)` (run on the provider before
  waiting for a sync); `spock.repset_add_table(set, table, synchronize_data,
  columns, row_filter, include_partitions)`, `spock.repset_add_seq`,
  `spock.reserved_object_add(name, kind, ...)` /
  `spock.reserved_object_remove(name, kind)`.

Practical: give every object you create the prefix `deep_` in a schema of
its own, so cleanup is one `DROP SCHEMA ... CASCADE` through
`replicate_ddl` plus a check that it went. Wait for replication with
`spock sub-wait-for-sync` or by polling a count on the target for up to
sixty seconds, never with a fixed sleep. Run anything longer than a minute
in the background with a generous timeout, and serialize SSH commands
against one host rather than fanning them out.

## 2. Scenarios

Record for each: the commands, the key output, PASS / FAIL / NOT RUN with
the reason, and timings where a wait was involved. Stop at the first
scenario whose cleanup you cannot complete.

1. **Baseline.** status, node-list, sub-list, sub-show-status (every
   subscription replicating), lag, spock version on every node (same
   build everywhere, note rc suffixes), the Spock GUCs on every node with
   `--compare`, `track_commit_timestamp` on everywhere, diff all clean,
   `--health_check spock` passing. Everything healthy, or stop and report.
2. **DDL from every node.** With `enable_ddl_replication` as deployed:
   CREATE SCHEMA and a table with a primary key from n1, another from n2,
   another from the last node, each through `replicate_ddl` (and once
   plainly, to see whether auto DDL picks it up and puts the table in a
   repset: check `spock.tables` on every node). Then ALTER TABLE ADD
   COLUMN with a default, CREATE INDEX, ALTER COLUMN TYPE, RENAME, DROP
   COLUMN, each from a different node, and confirm the schema matches
   everywhere with `diff schema`.
3. **DML in every direction.** From each node: INSERT a batch, UPDATE a
   batch, DELETE a batch, in that order, on rows the other nodes wrote.
   Round-trip check: a row inserted on n1, updated on n2, deleted on n3
   ends absent everywhere. `diff all` clean.
4. **Conflicts.** On one row, a concurrent UPDATE from two nodes (disable
   the subscriptions between them first, write on both, re-enable with
   immediate, then wait): last commit timestamp must win on every node,
   the same winner everywhere, and `spock.resolutions` must record the
   decision on the loser's side. Repeat for INSERT/INSERT with the same
   key, UPDATE/DELETE, and DELETE/DELETE. After each, `diff table` on that
   table must be clean. A row that differs between nodes after the waits
   is the headline finding.
5. **Delta-apply counters.** A table with a numeric column set to
   `LOG_OLD_VALUE=true, DELTA_APPLY_FUNCTION=spock.delta_apply` (check the
   syntax in this Spock version's README if ALTER TABLE refuses it).
   Concurrent `+1` loops on two nodes (one hundred each). The final value
   must be the sum, not either node's count, on every node.
6. **Sequences and Snowflake** (only with snowflake installed). `spock
   sequences`, a table with a `nextval` default on each node, concurrent
   inserts from two nodes, no duplicate keys anywhere. Without snowflake,
   show the collision and file it as a topology limitation.
7. **Tables Spock treats differently.** A table without a primary key
   (goes to `default_insert_only`; `spock no-primary-key` lists it; its
   UPDATEs must not replicate and that is expected), a partitioned table
   with two partitions (`spock.replicate_ddl`, rows into both partitions,
   `spock.tables` shows what was added), a table with a generated column,
   a TRUNCATE from one node (replicates by default in Spock 5: confirm).
8. **Large transactions and load.** One transaction of two hundred
   thousand rows from n1; time until the last row is on every peer; lag
   during and after. Then `app install --app pgbench` and `app run` on
   every Spock node at the same time for sixty seconds, so the same
   pgbench rows are hit from every node. When all runs end, wait for lag
   zero and run `diff table` on the four pgbench tables: they must
   converge, and `spock.resolutions` tells how many conflicts it took.
   Anything that does not converge is a finding.
9. **A peer goes away while the others write.** Stop Patroni on one Spock
   node (one without a standby, so no promotion happens). Write on the
   remaining nodes for about a minute; note the slot for the absent peer
   accumulating WAL in `spock lag`. Start it again: time until its
   subscriptions report replicating and the rows it missed are there; lag
   back to zero. Keep it down under two minutes.
10. **Apply-side errors and recovery.** Make the apply fail on one node
    only: for example a UNIQUE index on a secondary column that exists on
    n2 alone, then insert on n1 a row that violates it. Observe the
    subscription on n2 (down? retrying?), `spock.exception_log`, and
    whether `spock.exception_behaviour` discards the transaction or stops
    the subscription. Fix the cause, re-enable, confirm replication
    resumes and the rest of the backlog arrives in order.
11. **Replication-set filtering.** `repset-create deep_set`, add one table
    to it only, `sub-add-repset` on one subscription only: rows reach that
    subscriber and no other. `sub-remove-repset`, `repset-drop`, back to
    the baseline.
12. **Repair mode and read-only.** In one session on n1,
    `SELECT spock.repair_mode(true)` then an INSERT: the row must stay
    local. `db set-readonly on --node n2`: a write on n2 must be refused,
    replication into n2 must still apply (Spock bypasses the read-only
    GUC: confirm). `set-readonly off`.
13. **Resync.** Delete rows on n2 in repair mode so n2 diverges, confirm
    `diff table` reports it, then `spock sub-resync-table` (or
    `diff repair --source n1`) and confirm it is clean again. With lolor
    installed, store and read back a large object through it on two
    nodes.
14. **Apply worker restart under backlog.** Disable one subscription,
    write ten thousand rows on its provider, `service restart --component
    postgres` on the subscriber, enable the subscription with immediate:
    everything arrives, once, in order, no duplicates.
15. **Monitoring views tell the truth.** On every Spock node query
    `spock.node_status`, `spock.subscription_status`,
    `spock.subscription_stats`, `spock.lag_tracker`, `spock.worker_status`,
    `spock.system_status` and `spock.settings`, and `spock.slot_status` on
    each provider. Cross-check them against what you measured elsewhere:
    `subscriptions_replicating` must equal the real count from scenario 1;
    `lag_tracker.replication_lag_bytes` and `slot_status.retained_wal_bytes`
    must track the backlog you saw build and drain in scenarios 8 and 9 (run
    this during a peer outage if you can, so a non-zero lag is visible);
    `node_status.readonly_mode` and `apply_paused` must read false at rest;
    `subscription_stats.n_conflict` must be at least the conflicts scenario 4
    and 8 caused. `spock.events` must carry the lifecycle of what you did
    (subscription_disabled/enabled, worker_failed, sync_started). Run
    `spock.node_report()` once per node. Any view absent is a version note;
    any view that disagrees with the ground truth is a finding (bug in Spock
    or in this tool's status, say which and how you know).
16. **Skip and discard a stuck transaction.** This is the data-loss corner,
    so verify with `diff` and repair afterwards. Reuse the apply-error setup
    from scenario 10 (a constraint that exists on one subscriber only, then a
    write on a peer that violates it). Two mechanisms, run both:
    (a) **Discard** — with `spock.exception_behaviour` set so a failing
    transaction is dropped and the subscription continues (confirm the GUC's
    value first; do not change a node's configured behaviour by hand, only
    observe it, or set it through `db guc-set`/`db guc-reset` and put it
    back), cause the error and confirm the subscription keeps replicating
    later transactions, `subscription_stats.xacts_discarded` increments, a
    `transaction_discarded` event appears, and the offending row is in
    `spock.exception_log`. (b) **Skip** — with the behaviour that stops the
    subscription on error, cause the error, read `pending_exception_lsn` from
    `subscription_status`, call `spock.sub_alter_skiplsn(sub, lsn)` to set
    `sub_skip_lsn`, re-enable the subscription, and confirm the stuck
    transaction is skipped: `xacts_skipped` increments, a
    `transaction_skipped` event appears, `sub_skip_lsn` returns to `0/0`, and
    replication resumes on the backlog behind it. The skipped row is now
    missing on that node — prove it with `diff table`, then repair with
    `spock sub-resync-table` and confirm clean. Report skip as a
    deliberately lossy operator tool, not a bug.
17. **Node identity and metadata.** `spock.node_info()` on every node
    (`node_id`, `sysid`, `dbname`, `replication_sets`, `location`, `country`,
    `info`) — the ids must differ, the sysids must differ, the dbname must
    match the plan. `spock_version()`, `spock_version_num()` and
    `spock_max_proto_version()`/`spock_min_proto_version()` on every node
    (same build everywhere). `spock.node_alter()` on one node to set a
    `location`/`country` and merge an `info` patch; confirm it reaches the
    direct subscribers (`spock.node` on the peers), and
    `spock.node_refresh_info()` pulls a peer's refreshed metadata. Round-trip
    `spock.node_add_interface(node, 'deep_if', <same dsn>)` then
    `spock.sub_alter_interface` is exercised in scenario 19; here just
    confirm the interface shows in `spock.node_interface` and
    `spock.node_drop_interface` removes it. Do not `node_create`/`node_drop`
    — that dismantles the mesh.
18. **Replication-set management in full.** Beyond scenario 11's membership
    check: `repset_create deep_nodel` with `replicate_delete=false`, add a
    table, confirm an INSERT and UPDATE replicate but a DELETE does not, then
    `repset_alter` to turn delete back on and confirm it now does.
    `repset_add_table` with a `columns` projection (only the listed columns
    arrive on the subscriber) and with a `row_filter` (only matching rows
    arrive). `repset_add_seq` with `synchronize_data` and confirm the
    sequence value lands. `include_partitions` on a partitioned table adds
    the partitions. `reserved_object_add('deep_reserved','schema', ...)` then
    `reserved_object_remove` round-trips, and confirm a built-in row (spock,
    lolor, snowflake) cannot be removed. Drop every set and object you made.
19. **Subscription management in full.** `spock.sub_alter_sync`/
    `sub_alter_options`: set `apply_delay` to a few seconds on one
    subscription, confirm rows arrive delayed by that much, then reset to
    zero. `sub_alter_interface` to switch that subscription to the
    `deep_if` interface from scenario 17 and back to the original, confirming
    `sub_show_status` stays replicating across the switch. Confirm
    `sub_disable`/`sub_enable` with `immediate` true stops/starts at once and
    with false at transaction end. Confirm the forwarding rule: at most one
    enabled subscription on a node may forward, so enabling a second with
    forwarding active must fail (observe the error, then leave the node as it
    was). `sub_show_table`/`table_wait_for_sync`/`wait_slot_confirm_lsn` are
    the tools to lean on while waiting. Remove `deep_if` if scenario 17 left
    it.
20. **Logs.** `service logs --component postgres` on every Spock node:
    list every ERROR, FATAL, PANIC and every conflict line, and say which
    were expected from the scenarios above.
21. **Restore and verify.** Every `deep_` object, repset, extra index and
    pgbench dropped on every node (`replicate_ddl` plus a count of
    `deep_%` in `pg_namespace` and `spock.tables` on every node), every
    reserved object and extra interface (`deep_if`) removed, `sub_skip_lsn`
    back to `0/0` and no subscription in exception handling,
    subscriptions all replicating, lag zero, GUCs back to what step 1
    recorded (including `spock.exception_behaviour` if scenario 16 changed
    it), apply not paused, read-only off, diff all clean, `--health_check
    spock` passing, status exits zero. Anything you could not restore goes at
    the top of the report.

## 3. The report

Write it to the scratchpad as `spock-deep-test-report.md`, and summarize
it in the final message. Node names only: never a host address, hostname,
username, key path or password; the status output prints the address, so
redact it. Per scenario: what was done, what happened, the verdict, the
timings. End with a ranked list of findings, each labelled as one of:

- **bug in Spock**, with the version, the node's PostgreSQL version, and
  the exact observation;
- **bug in postgres-cluster-deployment**, with the file and the behavior;
- **topology limitation** (no Snowflake, single host, mixed versions),
  worth knowing but not fixing here.

Report faithfully. A step that hung or failed is reported with its output,
never guessed at.
