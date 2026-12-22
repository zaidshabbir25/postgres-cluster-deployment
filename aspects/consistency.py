#!/usr/bin/env python3
"""Consistency checking across a multi-master cluster.

The pgEdge CLI's `ace` module in the parts that matter operationally: find out
whether the nodes actually agree, and locate the disagreement precisely enough
to fix it.

Four comparisons, cheapest first:

    spock_diff    replication metadata — nodes, subscriptions, repsets
    repset_diff   which tables each node has in which replication set
    schema_diff   table, column, index and constraint definitions
    table_diff    the data itself

table_diff uses bucketed checksums rather than streaming whole tables to the
control machine. Each node hashes its own rows into N buckets keyed off the
primary key, and only the bucket digests cross the network — so comparing a
100M-row table costs N integers per node, not 100M rows. When buckets disagree,
only those buckets are drilled into, which is what makes locating a handful of
diverged rows in a large table practical.

A full-table hash would also work and be simpler, but it can only ever answer
"the same or not" — it cannot say which rows, which is the answer you need.
"""

import re

from aspects import pg_server_management as pg
from aspects import spock_operations

DEFAULT_BUCKETS = 64

# Chopping the trailing 's' gives "indexe", so name the singulars explicitly.
SINGULAR = {"columns": "column", "indexes": "index",
            "constraints": "constraint", "functions": "function"}
# Cap the rows pulled back when drilling into a mismatching bucket, so a table
# that has diverged wholesale reports a bounded sample rather than hanging.
# A bucket that hits the cap is reported as such: a silent sample once hid
# 67 of 100 diverged rows in a million-row table.
MAX_ROWS_PER_BUCKET = 5000

# The alias every row query uses for the table. `t` was the alias once, and
# `md5(t::text)` on a table with a column named t hashed that one column
# instead of the row: three real divergences were reported as "OK". Nothing
# sensible names a column this.
ROW = "_pgcd_row"

# How many primary keys one merge statement carries to the target.
MERGE_CHUNK = 500


def _lit(value):
    return "'" + str(value).replace("'", "''") + "'"


_TABLE = re.compile(r'''^(?:("(?:[^"]|"")+"|[^."]+)\.)?("(?:[^"]|"")+"|.+)$''')


def _split_table(table):
    """Split 'schema.table' into its parts, defaulting the schema to public.

    The name is taken as written, as the catalog has it: public.Orders is the
    table "Orders". Quoting it, public."Orders", means the same.
    """
    match = _TABLE.match(table)
    if not match:
        return "public", table

    def bare(part):
        if part.startswith('"') and part.endswith('"') and len(part) > 2:
            return part[1:-1].replace('""', '"')
        return part
    return bare(match.group(1) or "public"), bare(match.group(2))


def _ident(name):
    """An identifier for SQL, quoted only where PostgreSQL would fold it."""
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        return name
    return '"' + name.replace('"', '""') + '"'


def _qualified(table):
    return ".".join(_ident(part) for part in _split_table(table))


# A portable 32-bit bucket from any text: take the first 8 hex digits of the
# md5, read them as a bit(32), and fold to a non-negative int. Avoids hashtext(),
# which is an internal function whose result is not guaranteed across versions.
def _bucket_expr(key_expr, buckets):
    return (
        f"abs(('x' || substr(md5({key_expr}), 1, 8))::bit(32)::int) % {buckets}"
    )


# ---------------------------------------------------------------------------
# spock metadata
# ---------------------------------------------------------------------------


def spock_diff(executor_for, plan):
    """Compare Spock replication metadata across every Spock node.

    Returns (ok, report). Divergence here explains most "replication looks up
    but data is not arriving" situations: a node missing from one peer's
    spock.node, or a subscription that exists on one side only.
    """
    per_node, problems = {}, []

    for node in plan.spock_nodes:
        executor = executor_for(node)
        nodes = spock_operations.node_list(executor, plan, node)
        subs = spock_operations.sub_show_status(executor, plan, node)
        repsets = spock_operations.repset_list(executor, plan, node)

        if nodes is None:
            problems.append(f"{node.name}: cannot read {spock_operations.NODE_TABLE}")
            per_node[node.name] = {"reachable": False}
            continue

        per_node[node.name] = {
            "reachable": True,
            "nodes": sorted(r["node_name"] for r in nodes),
            "subscriptions": sorted(
                (s["subscription_name"], s["status"], s["provider_node"])
                for s in (subs or [])
            ),
            "repsets": sorted(r["set_name"] for r in (repsets or [])),
        }

    reachable = {n: d for n, d in per_node.items() if d.get("reachable")}
    expected_nodes = {n.name for n in plan.spock_nodes}

    # Every node should see every node, including itself.
    for name, data in reachable.items():
        missing = sorted(expected_nodes - set(data["nodes"]))
        extra = sorted(set(data["nodes"]) - expected_nodes)
        if missing:
            problems.append(f"{name}: spock.node is missing {', '.join(missing)}")
        if extra:
            problems.append(
                f"{name}: spock.node has unexpected node(s) {', '.join(extra)} "
                f"— left over from a removed node?"
            )

    # Each node should subscribe to every peer, and every subscription should
    # be replicating.
    for name, data in reachable.items():
        providers = {provider for _, _, provider in data["subscriptions"]}
        expected_providers = expected_nodes - {name}
        missing = sorted(expected_providers - providers)
        if missing:
            problems.append(
                f"{name}: no subscription to {', '.join(missing)}"
            )
        for sub_name, status, provider in data["subscriptions"]:
            if (status or "").lower() not in ("replicating", "running"):
                problems.append(
                    f"{name}: subscription {sub_name} (from {provider}) is "
                    f"{status!r}, not replicating"
                )

    # Replication sets should be identical everywhere.
    repset_sets = {name: set(d["repsets"]) for name, d in reachable.items()}
    if len(set(map(frozenset, repset_sets.values()))) > 1:
        for name, sets in repset_sets.items():
            others = set().union(*(s for n, s in repset_sets.items() if n != name))
            diff = sorted(others - sets)
            if diff:
                problems.append(
                    f"{name}: missing replication set(s) {', '.join(diff)} "
                    f"that other nodes have"
                )

    return (not problems), {"nodes": per_node, "problems": problems}


# ---------------------------------------------------------------------------
# replication set membership
# ---------------------------------------------------------------------------


def repset_diff(executor_for, plan, repset="default", schema="public"):
    """Compare which tables each node has in a replication set.

    A table present in the repset on one node but not another replicates in one
    direction only — writes flow one way and the nodes drift apart.
    """
    membership, problems = {}, []

    for node in plan.spock_nodes:
        entries = spock_operations.repset_list_tables(
            executor_for(node), plan, node, schema=schema
        )
        if entries is None:
            problems.append(f"{node.name}: cannot read replication set membership")
            continue
        membership[node.name] = {
            f"{e['schema']}.{e['table']}" for e in entries
            if repset in ("*", None, "") or e["set_name"] == repset
        }

    if len(membership) > 1:
        union = set().union(*membership.values())
        for name, tables in membership.items():
            missing = sorted(union - tables)
            if missing:
                problems.append(
                    f"{name}: repset {repset!r} is missing "
                    f"{', '.join(missing[:10])}"
                    + (f" (+{len(missing) - 10} more)" if len(missing) > 10 else "")
                )

    return (not problems), {
        "repset": repset,
        "membership": {n: sorted(t) for n, t in membership.items()},
        "problems": problems,
    }


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


def _schema_fingerprint(executor, plan, node, schema):
    """One row per object, hashed — a comparable digest of a node's schema."""
    # format_type, not information_schema: that one leaves out the scale of a
    # numeric and calls every array "ARRAY", so numeric(12,2) against
    # numeric(12,4) and text[] against int[] were reported as OK.
    columns = pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT c.relname || '.' || a.attname, "
        f"  format_type(a.atttypid, a.atttypmod) "
        f"    || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END "
        f"    || CASE WHEN a.attidentity <> '' "
        f"       THEN ' identity ' || a.attidentity::text ELSE '' END "
        f"    || CASE WHEN a.attgenerated <> '' "
        f"       THEN ' generated ' || a.attgenerated::text ELSE '' END "
        f"    || coalesce(' default ' || translate("
        f"       pg_get_expr(d.adbin, d.adrelid), chr(10) || chr(13), '  '), '') "
        f"FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        f"LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid "
        f"  AND d.adnum = a.attnum "
        f"WHERE c.relnamespace = {_lit(schema)}::regnamespace "
        f"AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        f"AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1;",
        ["object", "definition"], dbname=plan.db_name, node=node.name,
    )
    indexes = pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT indexname, indexdef FROM pg_indexes "
        f"WHERE schemaname = {_lit(schema)} ORDER BY 1;",
        ["object", "definition"], dbname=plan.db_name, node=node.name,
    )
    constraints = pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        f"WHERE connamespace = {_lit(schema)}::regnamespace ORDER BY 1;",
        ["object", "definition"], dbname=plan.db_name, node=node.name,
    )
    # Hashed, because a body runs over many lines. Functions that belong to an
    # extension are left to the extension's version. An aggregate has no
    # definition to ask for, so its result type stands in.
    functions = pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT p.proname || '(' || pg_get_function_identity_arguments(p.oid) "
        f"    || ')', "
        f"  CASE WHEN p.prokind = 'a' THEN 'aggregate ' "
        f"    || format_type(p.prorettype, NULL) "
        f"  ELSE md5(pg_get_functiondef(p.oid)) END "
        f"FROM pg_proc p WHERE p.pronamespace = {_lit(schema)}::regnamespace "
        f"AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.objid = p.oid "
        f"  AND e.classid = 'pg_proc'::regclass AND e.deptype = 'e') "
        f"ORDER BY 1;",
        ["object", "definition"], dbname=plan.db_name, node=node.name,
    )
    if columns is None or indexes is None or constraints is None \
            or functions is None:
        # A node that cannot be asked is not a node with an empty schema:
        # reporting every object as "missing on n2" sent an operator looking
        # for DDL drift during an outage.
        return None
    return {
        "columns": {r["object"]: r["definition"] for r in columns},
        "indexes": {r["object"]: r["definition"] for r in indexes},
        "constraints": {r["object"]: r["definition"] for r in constraints},
        "functions": {r["object"]: r["definition"] for r in functions},
    }


def schema_diff(executor_for, plan, schema="public"):
    """Compare column, index, constraint and function definitions.

    Compared against the first Spock node as the reference, because in a
    multi-master cluster there is no authoritative copy — the report says
    "differs from n1", not "is wrong".
    """
    fingerprints, problems = {}, []

    for node in plan.spock_nodes:
        fingerprint = _schema_fingerprint(executor_for(node), plan, node, schema)
        if fingerprint is None:
            problems.append(f"{node.name}: cannot read the schema — "
                            f"not compared")
            continue
        fingerprints[node.name] = fingerprint

    if len(plan.spock_nodes) < 2:
        return True, {"schema": schema, "problems": [],
                      "note": "only one Spock node — nothing to compare"}
    if len(fingerprints) < 2:
        return False, {"schema": schema, "problems": problems,
                       "reference": None, "differences": {}}

    reference_name = next(n.name for n in plan.spock_nodes
                          if n.name in fingerprints)
    reference = fingerprints[reference_name]
    differences = {}

    for name, fingerprint in fingerprints.items():
        if name == reference_name:
            continue
        node_diff = {}
        for category in SINGULAR:
            ref, other = reference[category], fingerprint[category]
            missing = sorted(set(ref) - set(other))
            extra = sorted(set(other) - set(ref))
            changed = sorted(
                key for key in set(ref) & set(other) if ref[key] != other[key]
            )
            if missing or extra or changed:
                node_diff[category] = {
                    "missing": missing, "extra": extra, "changed": changed,
                }
                noun = SINGULAR[category]
                for key in missing:
                    problems.append(f"{name}: {noun} {key} is missing "
                                    f"(present on {reference_name})")
                for key in extra:
                    problems.append(f"{name}: {noun} {key} is present but "
                                    f"absent on {reference_name}")
                for key in changed:
                    detail = ("" if category == "functions" else
                              f" ({ref[key]!r} vs {other[key]!r})")
                    problems.append(f"{name}: {noun} {key} differs from "
                                    f"{reference_name}{detail}")
        if node_diff:
            differences[name] = node_diff

    return (not problems), {
        "schema": schema,
        "reference": reference_name,
        "object_counts": {
            n: {c: len(f[c]) for c in SINGULAR}
            for n, f in fingerprints.items()
        },
        "differences": differences,
        "problems": problems,
    }


# ---------------------------------------------------------------------------
# table data
# ---------------------------------------------------------------------------


def primary_key_columns(executor, plan, node, table):
    """Ordered primary key columns, quoted for SQL where they need it, or []
    when the table has none."""
    schema, name = _split_table(table)
    result = pg.rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT quote_ident(a.attname) FROM pg_index i "
        f"JOIN pg_class c ON c.oid = i.indrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"JOIN unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true "
        f"JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum "
        f"WHERE i.indisprimary AND n.nspname = {_lit(schema)} "
        f"AND c.relname = {_lit(name)} ORDER BY k.ord;",
        dbname=plan.db_name, node=node.name,
    )
    return [r[0] for r in (result or [])]


def _pk_render(pk_columns):
    """The primary key as one text value, the same on every node."""
    return " || '|' || ".join(f"{ROW}.{c}::text" for c in pk_columns)


def _key_expr(pk_columns):
    key = pk_columns[0] if len(pk_columns) == 1 else \
        "(" + " || '|' || ".join(f"{ROW}.{c}::text" for c in pk_columns) + ")"
    return f"{ROW}.{key}::text" if len(pk_columns) == 1 else key


def _bucket_checksums(executor, plan, node, table, pk_columns, buckets,
                      where=None):
    """Per-bucket row count and digest for one node."""
    bucket = _bucket_expr(_key_expr(pk_columns), buckets)
    order = ", ".join(f"{ROW}.{c}" for c in pk_columns)
    filter_clause = f"WHERE {where} " if where else ""

    return pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT {bucket} AS bucket, count(*)::text, "
        f"  md5(string_agg(md5({ROW}::text), '' ORDER BY {order})) "
        f"FROM {_qualified(table)} {ROW} {filter_clause}"
        f"GROUP BY 1 ORDER BY 1;",
        ["bucket", "rows", "digest"],
        dbname=plan.db_name, node=node.name,
    )


def _bucket_rows(executor, plan, node, table, pk_columns, buckets, bucket,
                 where=None):
    """Per-row digests inside one bucket, for locating exact divergence.

    Returns ({pk: digest}, capped): capped is True when the bucket held more
    rows than MAX_ROWS_PER_BUCKET and the map is only the first slice.
    """
    bucket_expr = _bucket_expr(_key_expr(pk_columns), buckets)
    order = ", ".join(f"{ROW}.{c}" for c in pk_columns)
    # Parenthesised: in "bucket = 3 AND id = 5 OR id = 7" the OR would escape
    # the bucket and list the row once for every bucket drilled into.
    filter_clause = f"AND ({where}) " if where else ""

    result = pg.dict_rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT {_pk_render(pk_columns)}, md5({ROW}::text) "
        f"FROM {_qualified(table)} {ROW} "
        f"WHERE {bucket_expr} = {bucket} {filter_clause}"
        f"ORDER BY {order} LIMIT {MAX_ROWS_PER_BUCKET + 1};",
        ["pk", "digest"], dbname=plan.db_name, node=node.name,
    )
    result = result or []
    capped = len(result) > MAX_ROWS_PER_BUCKET
    return {r["pk"]: r["digest"] for r in result[:MAX_ROWS_PER_BUCKET]}, capped


def table_diff(executor_for, plan, table, buckets=DEFAULT_BUCKETS, where=None,
               drill_down=True, run_logger=None, reference=None):
    """Compare a table's data across every Spock node.

    Returns (ok, report). The report names the buckets that disagree and, when
    drill_down is on, the individual primary keys that differ — enough to hand
    to table_repair or to fix by hand. `reference` names the node the others
    are compared against; default the first Spock node.
    """
    nodes = plan.spock_nodes
    if len(nodes) < 2:
        return True, {"table": table, "problems": [],
                      "note": "only one Spock node — nothing to compare"}

    reference = plan.node(reference) if reference else nodes[0]
    pk_columns = primary_key_columns(executor_for(reference), plan, reference, table)
    if not pk_columns:
        exists = pg.scalar(
            executor_for(reference), reference.bin_dir, reference.pg_port,
            plan.db_user,
            f"SELECT to_regclass({_lit(_qualified(table))}) IS NOT NULL;",
            dbname=plan.db_name, node=reference.name, default="",
        )
        if exists == "f":
            return False, {"table": table, "problems": [
                f"{table} does not exist on {reference.name}"]}
        return False, {
            "table": table,
            "problems": [
                f"{table} has no primary key. Spock replicates only INSERTs for "
                f"such tables, and there is no stable key to compare rows by — "
                f"add a primary key or REPLICA IDENTITY FULL."
            ],
        }

    per_node, problems = {}, []
    for node in nodes:
        checksums = _bucket_checksums(
            executor_for(node), plan, node, table, pk_columns, buckets, where
        )
        if checksums is None:
            problems.append(f"{node.name}: cannot read {table}")
            continue
        per_node[node.name] = {b["bucket"]: (b["rows"], b["digest"])
                               for b in checksums}
        if run_logger:
            total = sum(int(r) for r, _ in per_node[node.name].values())
            run_logger.info(f"    {node.name}: {total} rows across "
                            f"{len(per_node[node.name])} buckets")

    if len(per_node) < 2:
        return False, {"table": table, "problems": problems}

    reference_name = reference.name
    reference_buckets = per_node.get(reference_name, {})
    mismatches = {}

    for name, node_buckets in per_node.items():
        if name == reference_name:
            continue
        differing = sorted(
            set(reference_buckets) | set(node_buckets),
            key=lambda b: int(b),
        )
        differing = [
            b for b in differing
            if reference_buckets.get(b) != node_buckets.get(b)
        ]
        if not differing:
            continue

        ref_rows = sum(int(r) for r, _ in reference_buckets.values())
        node_rows = sum(int(r) for r, _ in node_buckets.values())
        mismatches[name] = {
            "buckets": differing,
            "row_count_reference": ref_rows,
            "row_count_node": node_rows,
        }
        problems.append(
            f"{name}: {len(differing)} of {buckets} buckets differ from "
            f"{reference_name} ({node_rows} rows vs {ref_rows})"
        )

        if drill_down:
            differing_keys = {"only_on_reference": [], "only_on_node": [],
                              "different_values": []}
            capped = []
            for bucket in differing:
                ref_map, ref_capped = _bucket_rows(
                    executor_for(reference), plan, reference, table,
                    pk_columns, buckets, bucket, where,
                )
                node_map, node_capped = _bucket_rows(
                    executor_for(plan.node(name)), plan, plan.node(name), table,
                    pk_columns, buckets, bucket, where,
                )
                if ref_capped or node_capped:
                    capped.append(bucket)
                differing_keys["only_on_reference"] += sorted(
                    set(ref_map) - set(node_map)
                )
                differing_keys["only_on_node"] += sorted(
                    set(node_map) - set(ref_map)
                )
                differing_keys["different_values"] += sorted(
                    k for k in set(ref_map) & set(node_map)
                    if ref_map[k] != node_map[k]
                )
            mismatches[name]["keys"] = differing_keys
            counts = {k: len(v) for k, v in differing_keys.items()}
            problems.append(
                f"{name}: rows only on {reference_name}: "
                f"{counts['only_on_reference']}, only on {name}: "
                f"{counts['only_on_node']}, same key but different values: "
                f"{counts['different_values']}"
            )
            if capped:
                mismatches[name]["capped_buckets"] = capped
                problems.append(
                    f"{name}: {len(capped)} differing bucket(s) hold more than "
                    f"{MAX_ROWS_PER_BUCKET} rows, so the key list above is "
                    f"incomplete — rerun with --buckets "
                    f"{buckets * 16} or narrow with --where"
                )

    return (not mismatches and not problems), {
        "table": table,
        "primary_key": pk_columns,
        "buckets": buckets,
        "reference": reference_name,
        "where": where,
        "row_counts": {
            n: sum(int(r) for r, _ in b.values()) for n, b in per_node.items()
        },
        "mismatches": mismatches,
        "problems": problems,
    }


def _table_columns(executor, plan, node, table):
    """[(name, type, identity, generated)] in attnum order, or None."""
    schema, name = _split_table(table)
    return pg.rows(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT quote_ident(a.attname), format_type(a.atttypid, a.atttypmod), "
        f"  a.attidentity, a.attgenerated "
        f"FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE n.nspname = {_lit(schema)} AND c.relname = {_lit(name)} "
        f"AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum;",
        dbname=plan.db_name, node=node.name,
    )


def _merge_rows(executor, plan, source, target, table, pk_columns, keys,
                run_logger=None):
    """Upsert the rows behind `keys` from the source into the target.

    Spock's sub_resync_table can only COPY, and a COPY into a table that
    already holds the row fails on the primary key, so a merge has to move
    the rows itself: each chunk is read from the source over dblink and
    written with ON CONFLICT DO UPDATE, inside repair mode so the write stays
    on the target instead of replicating back round the mesh. Rows the target
    has and the source lacks are left alone — that is what a merge is for.
    """
    columns = _table_columns(executor, plan, target, table)
    if not columns:
        return False, f"cannot read the columns of {table} on {target.name}"
    writable = [(n, t) for n, t, _, generated in columns if not generated]
    names = ", ".join(n for n, _ in writable)
    definition = ", ".join(f"{n} {t}" for n, t in writable)
    overriding = ("OVERRIDING SYSTEM VALUE "
                  if any(identity == "a" for _, _, identity, _ in columns)
                  else "")
    updatable = [n for n, _ in writable if n not in pk_columns]
    conflict = (f"ON CONFLICT ({', '.join(pk_columns)}) DO UPDATE SET "
                + ", ".join(f"{n} = EXCLUDED.{n}" for n in updatable)
                if updatable else "ON CONFLICT DO NOTHING")
    dsn = source.dsn(plan.db_name, plan.db_user, plan.db_password)

    merged = 0
    for start in range(0, len(keys), MERGE_CHUNK):
        chunk = keys[start:start + MERGE_CHUNK]
        remote = (f"SELECT {names} FROM {_qualified(table)} {ROW} "
                  f"WHERE ({_pk_render(pk_columns)}) IN "
                  f"({', '.join(_lit(k) for k in chunk)})")
        sql = (f"SELECT spock.repair_mode(true); "
               f"INSERT INTO {_qualified(table)} ({names}) {overriding}"
               f"SELECT {names} FROM dblink({_lit(dsn)}, {_lit(remote)}) "
               f"AS {ROW}({definition}) {conflict};")
        code, output = pg.psql(
            executor, target.bin_dir, target.pg_port, plan.db_user, sql,
            dbname=plan.db_name, node=target.name, check=False, timeout=3600,
        )
        if code != 0:
            return False, (f"merge stopped after {merged} row(s) — "
                           f"{output.strip()[:300]}")
        merged += len(chunk)
        if run_logger:
            run_logger.info(f"    {target.name}: {merged}/{len(keys)} rows "
                            f"merged from {source.name}")
    return True, f"{merged} row(s) merged"


def table_repair(executor_for, plan, table, source_node_name, target_node_names=None,
                 truncate=True, run_logger=None):
    """Re-sync a diverged table on the target nodes from a chosen source.

    With `truncate`, Spock's own sub_resync_table empties the target's copy
    and refills it through the existing subscription: an exact copy of the
    source. Without it the target is *merged*: a diff finds the rows that
    are missing or different on the target and only those are written, from
    the source, over dblink; rows the target alone holds survive. (Spock's
    resync without truncate is not that — it COPYs into the non-empty table
    and fails on the first duplicate key — which is why the merge is done
    here.)

    This overwrites data on the target nodes. The caller is responsible for
    confirming that with whoever owns the data.
    """
    try:
        source = plan.node(source_node_name)
    except KeyError:
        return False, {"problems": [
            f"{source_node_name!r} is not a node in this cluster; Spock nodes "
            f"are {', '.join(n.name for n in plan.spock_nodes)}"
        ]}
    if not source.is_spock:
        return False, {"problems": [
            f"{source_node_name} is a standby, not a Spock node — it cannot be "
            f"a repair source"
        ]}

    targets = [
        n for n in plan.spock_nodes
        if n.name != source.name
        and (target_node_names is None or n.name in target_node_names)
    ]
    if not targets:
        return False, {"problems": ["no target nodes selected"]}

    results, problems = [], []
    if not truncate:
        return _merge_repair(executor_for, plan, table, source, targets,
                             run_logger)

    for target in targets:
        executor = executor_for(target)
        # zodan names subscriptions sub_<provider>_<subscriber>.
        subscription = f"sub_{source.name}_{target.name}"

        if run_logger:
            run_logger.info(
                f"    resyncing {table} on {target.name} from {source.name} "
                f"via {subscription}"
            )
        ok, output = spock_operations.sub_resync_table(
            executor, plan, target, subscription, _qualified(table),
            truncate=True
        )
        results.append({"node": target.name, "subscription": subscription,
                        "ok": ok, "output": output[:1000]})
        if not ok:
            problems.append(f"{target.name}: resync failed — {output[:300]}")
            continue

        synced, message = spock_operations.table_wait_for_sync(
            executor, plan, target, subscription, _qualified(table)
        )
        if not synced:
            problems.append(
                f"{target.name}: resync started but the table did not finish "
                f"synchronising — {message[:300]}"
            )

    return (not problems), {
        "table": table, "source": source.name,
        "targets": [t.name for t in targets],
        "results": results, "problems": problems,
    }


def _merge_repair(executor_for, plan, table, source, targets, run_logger=None):
    """The merge half of table_repair: diff first, then move only the rows
    the diff named. A target that already agrees is reported as such and
    left untouched."""
    ok, report = table_diff(executor_for, plan, table, reference=source.name,
                            run_logger=run_logger)
    if report.get("problems") and not report.get("mismatches"):
        return False, {"table": table, "source": source.name,
                       "targets": [t.name for t in targets], "results": [],
                       "problems": report["problems"]}
    pk_columns = report["primary_key"]
    results, problems = [], []
    for target in targets:
        mismatch = report["mismatches"].get(target.name)
        if not mismatch:
            results.append({"node": target.name, "ok": True,
                            "output": "already in agreement — nothing merged"})
            continue
        if mismatch.get("capped_buckets"):
            problems.append(
                f"{target.name}: the diff could not list every differing row "
                f"(buckets over {MAX_ROWS_PER_BUCKET} rows); merge refused — "
                f"rerun with more --buckets, or repair with truncate")
            continue
        keys = sorted(set(mismatch["keys"]["only_on_reference"])
                      | set(mismatch["keys"]["different_values"]))
        kept = len(mismatch["keys"]["only_on_node"])
        ok, message = _merge_rows(executor_for(target), plan, source, target,
                                  table, pk_columns, keys, run_logger)
        if kept:
            message += f"; {kept} row(s) only on {target.name} kept"
        results.append({"node": target.name, "ok": ok, "output": message})
        if not ok:
            problems.append(f"{target.name}: {message}")
    return (not problems), {
        "table": table, "source": source.name,
        "targets": [t.name for t in targets],
        "results": results, "problems": problems,
    }


# ---------------------------------------------------------------------------
# Combined
# ---------------------------------------------------------------------------


def full_check(executor_for, plan, schema="public", tables=None,
               buckets=DEFAULT_BUCKETS, run_logger=None):
    """Run every comparison and return one combined report."""
    report = {"cluster": plan.cluster_name, "schema": schema, "checks": {}}

    for name, runner in (
        ("spock", lambda: spock_diff(executor_for, plan)),
        ("repset", lambda: repset_diff(executor_for, plan, schema=schema)),
        ("schema", lambda: schema_diff(executor_for, plan, schema=schema)),
    ):
        if run_logger:
            run_logger.info(f"  checking {name}")
        ok, result = runner()
        report["checks"][name] = {"ok": ok, **result}

    if tables is None:
        node = plan.spock_nodes[0]
        from aspects import db_operations
        listed = db_operations.list_tables(
            executor_for(node), plan, node, schema=schema
        ) or []
        tables = [f"{t['schema']}.{t['table']}" for t in listed]

    report["checks"]["tables"] = {}
    for table in tables:
        if run_logger:
            run_logger.info(f"  checking table {table}")
        ok, result = table_diff(
            executor_for, plan, table, buckets=buckets, run_logger=run_logger
        )
        report["checks"]["tables"][table] = {"ok": ok, **result}

    problems = []
    for name, check in report["checks"].items():
        if name == "tables":
            for table, result in check.items():
                problems += [f"{table}: {p}" for p in result.get("problems", [])]
        else:
            problems += [f"{name}: {p}" for p in check.get("problems", [])]

    report["problems"] = problems
    report["ok"] = not problems
    return report["ok"], report
