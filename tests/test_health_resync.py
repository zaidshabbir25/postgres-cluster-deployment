#!/usr/bin/env python3
"""A sync loop must not read as a healthy cluster.

A live deep test left a table stuck mid-sync (an extension table resynced
one-sidedly), yet the status script said "No problems detected" because it
never read spock.local_sync_status. spock_management.tables_resyncing reads it;
these pin that it reports a stuck table and stays quiet when all are ready.
"""

from aspects import spock_management
from aspects.cluster_model import ClusterPlan, Host, Node, ROLE_SPOCK
from tests.conftest import FakeExecutor


def one_node():
    plan = ClusterPlan(
        cluster_name="pgedge", db_password="pw",
        hosts=[Host(name="local", address="10.0.1.10")],
        nodes=[Node(name="n1", role=ROLE_SPOCK, host="local",
                    address="10.0.1.10", pg_port=5432, restapi_port=8008,
                    data_dir="/var/lib/pgedge/n1", scope="pgedge-n1",
                    config_file="c", pgpass_file="p",
                    bin_dir="/usr/pgsql-17/bin")])
    return plan, plan.spock_nodes[0]


def test_a_table_stuck_mid_sync_is_reported():
    plan, node = one_node()
    executor = FakeExecutor(replies={
        "local_sync_status": (True, "public|spatial_ref_sys|d\n"),
    })

    rows = spock_management.tables_resyncing(executor, plan, node)

    assert rows == [{"schema": "public", "table": "spatial_ref_sys",
                     "status": "d"}]


def test_no_tables_resyncing_is_an_empty_list():
    plan, node = one_node()
    executor = FakeExecutor(replies={"local_sync_status": (True, "\n")})

    assert spock_management.tables_resyncing(executor, plan, node) == []


def test_a_query_error_is_not_a_false_alarm():
    plan, node = one_node()
    # An older Spock without the table/view: psql fails, and we must not invent
    # a problem out of a failed read.
    executor = FakeExecutor(replies={"local_sync_status": (False, "ERROR: no")})

    assert spock_management.tables_resyncing(executor, plan, node) == []
