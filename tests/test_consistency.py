#!/usr/bin/env python3
"""What an ACE deep test on a live cluster taught the tool's own `diff`.

Seven findings, each pinned here: a column named `t` made the row hash
hash that column alone; `--no-truncate` promised a merge that Spock's resync
cannot do; the drill-down silently stopped short; a last row ending
in NULL lost a field to strip(); the ace health check failed on a schema with
no tables; its workspace was root's; and a node that could not be read was
reported as a node with every object missing.
"""

import pytest

from aspects import consistency
from aspects import pg_server_management as pg
from aspects.cluster_model import ClusterPlan, Host, Node, ROLE_SPOCK
from aspects.health_check import runner as regression
from tests.conftest import FakeExecutor
from tests.test_health_check_suites import plan_with, ready


def node(name, port):
    return Node(name=name, role=ROLE_SPOCK, host="local", address="10.0.1.10",
                pg_port=port, restapi_port=8000 + port % 100,
                data_dir=f"/var/lib/pgedge/{name}", scope=f"pgedge-{name}",
                config_file="c", pgpass_file="p", bin_dir="/usr/pgsql-17/bin")


def two_nodes():
    return ClusterPlan(cluster_name="pgedge", db_password="pw",
                       hosts=[Host(name="local", address="10.0.1.10")],
                       nodes=[node("n1", 5432), node("n2", 5433)])


SEP = "\x1f"
# In the query that reads rows, and in no checksum query.
READ_ROWS = "::text) FROM"


def per_node(replies_by_port):
    """One fake per node, told apart by the port in the psql command."""
    class Executor(FakeExecutor):
        def _answer(self, command):
            self.commands.append(command)
            for port, replies in replies_by_port.items():
                if f"-p {port} " in command:
                    for fragment, reply in replies.items():
                        if fragment in command:
                            return reply
            for fragment, reply in self.replies.items():
                if fragment in command:
                    return reply
            return True, ""
    executor = Executor()
    return lambda n: executor, executor


# ---------------------------------------------------------------------------
# 1. the row hash covers the row, whatever the columns are called
# ---------------------------------------------------------------------------


def test_the_row_is_hashed_under_an_alias_no_column_can_shadow():
    plan = two_nodes()
    executor_for, executor = per_node({})
    executor.replies = {"pg_index": (True, "id\n")}

    consistency.table_diff(executor_for, plan, "public.rows")

    hashes = [c for c in executor.commands if "string_agg" in c]
    assert hashes
    assert all(f"md5({consistency.ROW}::text)" in c for c in hashes)
    assert all("md5(t::text)" not in c for c in hashes)
    assert consistency.ROW.startswith("_"), "not a name a column would carry"


# ---------------------------------------------------------------------------
# 3. a bucket past the cap is said to be
# ---------------------------------------------------------------------------


def test_rows_past_the_limit_are_reported_not_passed_off_as_complete(monkeypatch):
    monkeypatch.setattr(consistency, "MAX_DRILL_ROWS", 4)
    plan = two_nodes()
    executor_for, executor = per_node({
        5432: {"string_agg": (True, f"0{SEP}3{SEP}aaa\n1{SEP}3{SEP}ccc\n"),
               READ_ROWS: (True, f"1{SEP}x\n2{SEP}y\n3{SEP}z\n")},
        5433: {"string_agg": (True, f"0{SEP}3{SEP}bbb\n1{SEP}3{SEP}ddd\n"),
               READ_ROWS: (True, f"1{SEP}x\n2{SEP}Y\n3{SEP}z\n")},
    })
    executor.replies = {"pg_index": (True, "id\n")}

    ok, report = consistency.table_diff(executor_for, plan, "public.rows", buckets=2)

    assert ok is False
    assert report["mismatches"]["n2"]["incomplete"] is True
    assert report["mismatches"]["n2"]["keys"]["different_values"] == ["2"]
    assert any("incomplete" in p and "about 3 more" in p
               for p in report["problems"])
    reads = [c for c in executor.commands if READ_ROWS in c]
    assert all("IN (0)" in c for c in reads), "whole groups or none"


def test_the_number_of_scans_does_not_grow_with_the_buckets_that_differ():
    """One scan per bucket and node took 98 seconds on a million rows."""
    plan = two_nodes()
    big = {n: "".join(f"{b}{SEP}15000{SEP}{n}{b}\n" for b in range(64))
           for n in ("a", "b")}
    executor_for, executor = per_node({
        5432: {"string_agg": (True, big["a"]), READ_ROWS: (True, f"1{SEP}x\n")},
        5433: {"string_agg": (True, big["b"]), READ_ROWS: (True, f"1{SEP}y\n")},
    })
    executor.replies = {"pg_index": (True, "id\n")}

    consistency.table_diff(executor_for, plan, "public.rows")

    scans = [c for c in executor.commands if "FROM public.rows" in c]
    assert len(scans) == 6, "buckets, groups, rows — on two nodes"
    assert any("* 150" in c for c in scans), "15000 rows in groups of 100"


def test_rows_that_cannot_be_read_are_not_reported_as_missing():
    plan = two_nodes()
    executor_for, executor = per_node({
        5432: {"string_agg": (True, f"0{SEP}2{SEP}aaa\n"),
               READ_ROWS: (True, f"1{SEP}x\n2{SEP}y\n")},
        5433: {"string_agg": (True, f"0{SEP}2{SEP}bbb\n"),
               READ_ROWS: (False, "connection refused")},
    })
    executor.replies = {"pg_index": (True, "id\n")}

    ok, report = consistency.table_diff(executor_for, plan, "public.rows")

    assert ok is False
    assert "keys" not in report["mismatches"]["n2"]
    assert any("could not be read" in p for p in report["problems"])


# ---------------------------------------------------------------------------
# 2. --no-truncate merges, because Spock's resync cannot
# ---------------------------------------------------------------------------


def merge_cluster(diff_keys_only_on_source=("7",), different=("9",), extra=("42",)):
    plan = two_nodes()
    source_rows = "".join(f"{k}{SEP}s\n" for k in sorted(
        set(diff_keys_only_on_source) | set(different) | {"1"}))
    target_rows = "".join(f"{k}{SEP}{'t' if k in different else 's'}\n"
                          for k in sorted(set(different) | set(extra) | {"1"}))
    executor_for, executor = per_node({
        5432: {"string_agg": (True, f"0{SEP}3{SEP}aaa\n"),
               READ_ROWS: (True, source_rows)},
        5433: {"string_agg": (True, f"0{SEP}3{SEP}bbb\n"),
               READ_ROWS: (True, target_rows),
               "format_type": (True, f"id{SEP}bigint{SEP}{SEP}\nv{SEP}text{SEP}{SEP}\n")},
    })
    executor.replies = {"pg_index": (True, "id\n")}
    return plan, executor_for, executor


def test_a_merge_writes_only_the_rows_the_diff_named_and_keeps_the_targets_extras():
    plan, executor_for, executor = merge_cluster()

    ok, report = consistency.table_repair(executor_for, plan, "public.rows", "n1",
                                          truncate=False)

    assert ok is True, report
    assert not executor.ran("sub_resync_table"), "Spock's COPY would hit the pkey"
    merge = next(c for c in executor.commands if "dblink" in c)
    assert "-p 5433" in merge, "written on the target"
    assert "repair_mode(true)" in merge, "kept off the mesh"
    assert "ON CONFLICT (id) DO UPDATE SET v = EXCLUDED.v" in merge
    assert "'7'" in merge and "'9'" in merge, "missing and different rows"
    assert "'42'" not in merge, "the target's own row is not touched"
    assert "42 row(s) only on n2 kept" not in report["results"][0]["output"]
    assert "1 row(s) only on n2 kept" in report["results"][0]["output"]
    assert "2 row(s) merged" in report["results"][0]["output"]


def test_a_merge_result_carries_output_not_a_subscription_key():
    # The CLI printer for `diff repair` read entry['subscription'] on every
    # result, which the merge path (--no-truncate) does not set — a KeyError
    # that crashed after the repair had already run. The merge records what it
    # did in 'output' instead; the truncate path is the one with a subscription.
    plan, executor_for, executor = merge_cluster()

    _, report = consistency.table_repair(executor_for, plan, "public.rows", "n1",
                                         truncate=False)

    for entry in report["results"]:
        assert "subscription" not in entry
        assert "output" in entry


def test_a_target_that_already_agrees_is_left_alone():
    plan = two_nodes()
    executor_for, executor = per_node({
        5432: {"string_agg": (True, f"0{SEP}1{SEP}same\n")},
        5433: {"string_agg": (True, f"0{SEP}1{SEP}same\n")},
    })
    executor.replies = {"pg_index": (True, "id\n")}

    ok, report = consistency.table_repair(executor_for, plan, "public.rows", "n1",
                                          truncate=False)

    assert ok is True
    assert "nothing merged" in report["results"][0]["output"]
    assert not executor.ran("dblink") and not executor.ran("sub_resync_table")


def test_a_merge_the_diff_could_not_list_fully_is_refused(monkeypatch):
    monkeypatch.setattr(consistency, "MAX_DRILL_ROWS", 1)
    plan, executor_for, executor = merge_cluster()

    ok, report = consistency.table_repair(executor_for, plan, "public.rows", "n1",
                                          truncate=False)

    assert ok is False
    assert any("merge refused" in p for p in report["problems"])
    assert not executor.ran("dblink")


def test_a_truncating_repair_still_goes_through_spock():
    plan, executor_for, executor = merge_cluster()

    consistency.table_repair(executor_for, plan, "public.rows", "n1", truncate=True)

    assert executor.ran("sub_resync_table") and not executor.ran("dblink")


# ---------------------------------------------------------------------------
# 4. a last row ending in NULL keeps its field
# ---------------------------------------------------------------------------


def test_a_trailing_null_in_the_last_row_survives_parsing():
    executor = FakeExecutor(replies={"SELECT": (True, f"1{SEP}a\n2{SEP}\n")})

    result = pg.rows(executor, "/usr/pgsql-17/bin", 5432, "postgres", "SELECT 1")

    assert result == [["1", "a"], ["2", ""]]


def test_blank_lines_are_still_skipped():
    executor = FakeExecutor(replies={"SELECT": (True, f"\n1{SEP}a\n  \n")})

    assert pg.rows(executor, "/usr/pgsql-17/bin", 5432, "postgres", "SELECT 1") \
        == [["1", "a"]]


# ---------------------------------------------------------------------------
# 7. a node that cannot be read is not a node with nothing in it
# ---------------------------------------------------------------------------


def test_an_unreadable_node_is_reported_as_unreadable_not_as_missing_everything():
    plan = two_nodes()
    executor_for, executor = per_node({
        5432: {"FROM pg_attribute": (True, f"rows.id{SEP}bigint not null\n"),
               "pg_indexes": (True, f"rows_pkey{SEP}CREATE UNIQUE INDEX ...\n"),
               "pg_constraint": (True, f"rows_pkey{SEP}PRIMARY KEY (id)\n")},
        5433: {"FROM pg_attribute": (False, "connection refused"),
               "pg_indexes": (False, "connection refused"),
               "pg_constraint": (False, "connection refused")},
    })

    ok, report = consistency.schema_diff(executor_for, plan)

    assert ok is False
    assert report["problems"] == ["n2: cannot read the schema — not compared"]
    assert not any("missing" in p for p in report["problems"])


# ---------------------------------------------------------------------------
# 5 + 6. the ace health check
# ---------------------------------------------------------------------------


def test_nothing_to_compare_is_not_a_failed_check():
    plan = plan_with()
    executor = ready(**{
        "command -v ace": (True, ""),
        "schema-diff": (False, "ERRO no tables found in schema public"),
        "repset-diff": (False, "ERRO no tables found in replication set default"),
    })

    result = regression.suite_for("ace").run(executor, plan, plan.node("n1"), "installed")

    assert result.status == regression.PASSED, result.detail
    assert result.tests["failed"] == 0


def test_a_real_mismatch_still_fails():
    plan = plan_with()
    executor = ready(**{"command -v ace": (True, ""),
                        "spock-diff": (True, "nodes DO NOT MATCH")})

    result = regression.suite_for("ace").run(executor, plan, plan.node("n1"), "installed")

    assert result.status == regression.FAILED


def ace_verdict(**replies):
    plan = plan_with()
    executor = ready(**{"command -v ace": (True, ""), **replies})
    return regression.suite_for("ace").run(executor, plan, plan.node("n1"),
                                           "installed")


def test_spock_metadata_drift_fails_although_ace_exits_zero():
    """ACE's own output on a cluster with a table in the default set on one
    node only. The check read it as ok."""
    result = ace_verdict(**{"spock-diff": (True, (
        "===== Spock Diff =====\n\nComparing n1 vs n2:\n"
        "✘ Differences found:\n"
        "    Table placement in replication sets differs:\n"
        "      - Table 'public.t':\n"))})

    assert result.status == regression.FAILED
    assert result.tests == {"total": 3, "passed": 2, "failed": 1}
    assert "spock-diff" in result.output and "Differences found" in result.output


def test_no_differences_found_is_a_pass():
    result = ace_verdict(**{"spock-diff": (True, (
        "Comparing n1 vs n2:\n✔ No differences found.\n"
        "  Replication rules are the same for n1 and n2\n"))})

    assert result.status == regression.PASSED, result.output


def test_a_matching_table_passes_although_ace_logs_the_word_mismatches():
    """ACE prints this line for every table it compares. Reading it as a
    difference failed the check on every cluster that had a table."""
    clean = ("INFO Initial hash calculations complete. Proceeding with "
             "comparisons for mismatches...\nINFO ✔ TABLES MATCH\n"
             "INFO   1 table(s) are identical:\n")
    result = ace_verdict(**{"schema-diff": (True, clean),
                            "repset-diff": (True, clean)})

    assert result.status == regression.PASSED, result.output


def test_a_table_in_the_set_on_some_nodes_only_fails_with_equal_rows():
    result = ace_verdict(**{"repset-diff": (True, (
        "INFO TABLES MATCH\nINFO   3 table(s) are identical:\n"
        "WARN   1 table(s) not present on all nodes:\n"
        "WARN     - public.t found on [n2] but missing from [n1]\n"))})

    assert result.status == regression.FAILED
    assert "1 table(s) not present on all nodes" in result.output


def test_the_workspace_belongs_to_the_database_user_who_runs_ace():
    plan = plan_with()
    executor = ready(**{"command -v ace": (True, "")})

    regression.suite_for("ace").run(executor, plan, plan.node("n1"), "installed")

    workspace = f"{regression.REGRESSION_ROOT}/ace"
    assert any(f"chown -R {plan.db_user} {workspace}" in c for c in executor.commands)


# ---------------------------------------------------------------------------
# a --where with an OR stays inside its bucket
# ---------------------------------------------------------------------------


def test_a_where_with_an_or_does_not_escape_the_bucket():
    """Without parentheses `bucket = 0 AND id = 5 OR id = 7` returns row 7 for
    every bucket drilled into, and it is listed that many times."""
    plan, executor_for, executor = merge_cluster()

    consistency.table_diff(executor_for, plan, "public.rows",
                           where="id = 5 OR id = 7")

    drills = [c for c in executor.commands if READ_ROWS in c]
    assert drills
    assert all("AND (id = 5 OR id = 7)" in c for c in drills)


# ---------------------------------------------------------------------------
# `diff repair` reports a merge, which goes through no subscription
# ---------------------------------------------------------------------------


def run_repair(monkeypatch, *flags):
    from deployment import cli, ops_cli

    plan, executor_for, _ = merge_cluster()
    monkeypatch.setattr(ops_cli, "_load", lambda args: (plan, {}))
    monkeypatch.setattr(ops_cli.node_access, "executor_pool",
                        lambda plan: (executor_for, {}))
    monkeypatch.setattr(consistency.spock_operations, "table_wait_for_sync",
                        lambda *a, **k: (True, ""))
    args = cli.build_parser().parse_args(
        ["diff", "repair", "public.rows", "--source", "n1", "--yes", *flags])
    return ops_cli.cmd_diff(args)


def test_repair_without_truncate_prints_what_was_merged(monkeypatch, capsys):
    """It merged the rows and then died on a KeyError printing the result."""
    assert run_repair(monkeypatch, "--no-truncate") == 0

    out = capsys.readouterr().out
    assert "OK n2 — 2 row(s) merged; 1 row(s) only on n2 kept" in out
    assert "public.rows merged from n1" in out


def test_repair_with_truncate_still_names_the_subscription(monkeypatch, capsys):
    assert run_repair(monkeypatch) == 0

    out = capsys.readouterr().out
    assert "OK n2 via sub_n1_n2" in out
    assert "public.rows resynced from n1" in out


# ---------------------------------------------------------------------------
# names PostgreSQL would fold to lower case
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("given, sql", [
    ("public.rows", "public.rows"),
    ("rows", "public.rows"),
    ("public.Orders", 'public."Orders"'),
    ('public."Orders"', 'public."Orders"'),
    ('"My Schema"."a.b"', '"My Schema"."a.b"'),
    ('public.we"ird', 'public."we""ird"'),
])
def test_a_table_name_is_taken_as_the_catalog_has_it(given, sql):
    assert consistency._qualified(given) == sql


def test_a_mixed_case_table_is_compared_and_repaired_under_its_own_name():
    plan, executor_for, executor = merge_cluster()
    executor.replies = {"pg_index": (True, '"Id"\n')}

    ok, report = consistency.table_repair(executor_for, plan, "public.Orders",
                                          "n1", truncate=False)
    consistency.table_repair(executor_for, plan, "public.Orders", "n1")

    assert ok is True, report
    assert any("relname = " in c and "Orders" in c and '"Orders"' not in c
               for c in executor.commands), "the catalog has the bare name"
    data = [c for c in executor.commands if "string_agg" in c or "INSERT" in c
            or "sub_resync_table" in c]
    assert data and all('public."Orders"' in c for c in data)
    assert any('ON CONFLICT ("Id")' in c for c in data)


def test_a_table_that_is_not_there_is_not_called_keyless():
    plan = two_nodes()
    executor_for, executor = per_node({})
    executor.replies = {"to_regclass": (True, "f\n")}

    ok, report = consistency.table_diff(executor_for, plan, "public.nosuch")

    assert ok is False
    assert report["problems"] == ["public.nosuch does not exist on n1"]


# ---------------------------------------------------------------------------
# schema differences that used to read as OK
# ---------------------------------------------------------------------------


def schemas(first, second):
    executor_for, executor = per_node({5432: first, 5433: second})
    return consistency.schema_diff(executor_for, two_nodes()) + (executor,)


def test_a_type_is_compared_in_full():
    """information_schema gives numeric(12,2) and numeric(12,4) one
    description, and text[] and int[] another."""
    ok, report, executor = schemas(
        {"FROM pg_attribute": (True, f"t.n{SEP}numeric(12,2)\nt.a{SEP}text[]\n")},
        {"FROM pg_attribute": (True, f"t.n{SEP}numeric(12,4)\nt.a{SEP}integer[]\n")})

    assert ok is False
    assert any("t.n differs" in p and "numeric(12,4)" in p
               for p in report["problems"])
    assert any("t.a differs" in p for p in report["problems"])
    assert executor.ran("format_type(a.atttypid, a.atttypmod)")


def test_functions_are_compared_without_the_extensions_own():
    ok, report, executor = schemas(
        {"FROM pg_proc": (True, f"f(integer){SEP}aaa\ng(){SEP}x\n")},
        {"FROM pg_proc": (True, f"f(integer){SEP}bbb\n")})

    assert ok is False
    assert report["problems"] == [
        "n2: function g() is missing (present on n1)",
        "n2: function f(integer) differs from n1"]
    assert any("FROM pg_proc" in c and "pg_depend" in c
               for c in executor.commands)
