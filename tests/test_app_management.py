#!/usr/bin/env python3
"""Installing a workload changes the replication of its own tables only.

It used to add every table in public to the default set, on the first node
alone: tables someone had left out on purpose started replicating, one way.
"""

import re

import pytest

from aspects import app_management
from tests.conftest import FakeExecutor
from tests.test_health_check_suites import plan_with


def install(app, replies=None, **kwargs):
    executor = FakeExecutor(replies=replies or {})
    ok, report = app_management.install(lambda node: executor, plan_with(),
                                        app=app, **kwargs)
    return ok, report, executor


def added(executor):
    return [re.search(r"public\.(\w+)", c).group(1)
            for c in executor.commands if "repset_add_table" in c]


@pytest.mark.parametrize("app, tables", [
    ("pgbench", ["pgbench_branches", "pgbench_tellers", "pgbench_accounts",
                 "pgbench_history"]),
    ("sample", ["customers", "orders", "order_items"]),
])
def test_only_the_workloads_own_tables_join_the_set(app, tables):
    ok, report, executor = install(app)

    assert ok is True, report
    assert added(executor) == tables
    assert not executor.ran("repset_add_all_tables")


def test_what_install_adds_is_what_remove_drops():
    for app in app_management.APPS:
        _, _, executor = install(app)
        dropper = FakeExecutor()
        app_management.remove(lambda node: dropper, plan_with(), app=app)

        for table in added(executor):
            assert any("DROP TABLE" in c and f" {table} " in c
                       for c in dropper.commands), table


def test_no_repset_adds_nothing():
    _, _, executor = install("pgbench", add_to_repset=False)

    assert added(executor) == []


def test_a_table_already_in_the_set_is_not_a_failure():
    ok, report, _ = install("sample", replies={
        "repset_add_table": (False, "ERROR: table is already in the set")})

    assert ok is True, report


def test_a_table_that_cannot_be_added_fails_and_is_named():
    ok, report, _ = install("sample", replies={
        "repset_add_table": (False, "ERROR: permission denied")})

    assert ok is False
    assert any("customers" in p and "permission denied" in p
               for p in report["problems"])


def test_someone_elses_table_without_a_key_is_not_reported_as_ours():
    _, report, _ = install("sample", replies={
        "relreplident": (True, "public\x1ftheirs\x1fd\n")})

    assert report["warnings"] == []


def test_the_sample_data_is_sql_postgres_accepts():
    """str.format leaves %% as it is, and `integer %% integer` is an error:
    the sample workload never installed."""
    _, _, executor = install("sample")

    data = next(c for c in executor.commands if "INSERT INTO customers" in c)
    assert "%%" not in data and "g % 3" in data


def test_pgbench_history_sequence_is_offset_per_node():
    """pgbench_history's key was a plain bigserial, so every node's sequence
    started at 1 and two nodes writing at once collided on the key. install
    now gives each node a disjoint band (node_offset), guarded by to_regclass
    so a node that has not yet received the sequence is a no-op."""
    _, report, executor = install("pgbench")

    everything = "\n".join(executor.commands)
    assert "pgbench_history_hid_seq" in everything
    assert "to_regclass" in everything
    # n1 is index 0 -> band starts at 1; n2 is index 1 -> 1_000_000_000 + 1.
    assert ", 1, false)" in everything
    plan = plan_with()
    assert str(app_management.node_offset(plan, plan.spock_nodes[1]) + 1) \
        in everything
    assert "1000000001" in everything


def test_sample_install_offsets_no_pgbench_sequence():
    _, _, executor = install("sample")

    assert "pgbench_history_hid_seq" not in "\n".join(executor.commands)
