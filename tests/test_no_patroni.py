#!/usr/bin/env python3
"""A cluster deployed without Patroni: Spock nodes run under pg_ctl.

The HA layer is optional. Saying no to it at deploy time (--no-patroni) has
to take Patroni and etcd out of every path — the deploy steps, service
control, status, add-node, remove-node, cleanup, the failover suite — without
changing what Spock sees. These tests pin the seams.
"""

import pytest

from aspects import (cluster_services, components, db_operations, health,
                     pg_instance, patroni_management)
from aspects.cluster_model import ClusterPlan, Host
from aspects.health_check import failover
from deployment import cli, deploy_cluster, topology
from tests.conftest import FakeExecutor


def plan_without_patroni(node_count=2):
    hosts = [Host(name="h0", address="10.0.1.10")]
    plan, _ = topology.plan_cluster(hosts, "pgedge", node_count=node_count,
                                    ha="none")
    plan.pg_version = "17.12"
    plan.spock_major = "60"
    for host in plan.hosts:
        host.family = "rhel"
        host.bin_dir = "/usr/pgsql-17/bin"
    for node in plan.nodes:
        node.bin_dir = "/usr/pgsql-17/bin"
        node.pg_version = "17.12"
    return plan


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


def test_patroni_is_the_default_so_old_state_files_still_mean_it():
    plan = ClusterPlan(cluster_name="old")

    assert plan.ha == "patroni"
    assert plan.uses_patroni


def test_a_cluster_without_patroni_has_no_etcd_and_configs_in_the_data_dir():
    plan = plan_without_patroni()

    assert not plan.uses_patroni
    assert plan.etcd_hosts == []
    assert all(n.config_file == f"{n.data_dir}/postgresql.conf" for n in plan.nodes)
    assert all(n.is_spock for n in plan.nodes)


def test_standbys_are_refused_without_patroni():
    hosts = [Host(name="h0", address="10.0.1.10"), Host(name="h1", address="10.0.1.11")]

    with pytest.raises(topology.TopologyError, match="need Patroni"):
        topology.plan_cluster(hosts, "pgedge", node_count=2,
                              standby_of=["n1"], ha="none")


def test_an_unknown_ha_mode_is_refused():
    with pytest.raises(topology.TopologyError, match="ha must be"):
        topology.plan_cluster([Host(name="h0", address="10.0.1.10")], "pgedge",
                              node_count=1, ha="keepalived")


def test_the_summary_says_there_is_no_ha_layer():
    plan = plan_without_patroni()

    text = "\n".join(plan.summary_lines())

    assert "HA             : none" in text
    assert "etcd           :" not in text


def test_the_component_list_has_no_patroni_or_etcd_row():
    names = [row["name"] for row in components.rows(plan_without_patroni())]

    assert "Patroni" not in names and "etcd" not in names
    assert names[:2] == ["PostgreSQL", "spock60"]


def test_the_cli_flag_reaches_the_plan():
    parser = cli.build_parser()

    deploy = parser.parse_args(["deploy", "--no-patroni"])
    plan = parser.parse_args(["plan", "--no-patroni"])

    assert deploy.no_patroni and plan.no_patroni


# ---------------------------------------------------------------------------
# the deploy flow
# ---------------------------------------------------------------------------


def step_names(plan):
    """The steps run() would take, with every step stubbed to succeed.

    The real run logger, because run() reads its step counters at the end;
    the autouse fixture keeps its files in a temporary directory.
    """
    from aspects.logging_setup import RunLogger

    deployer = deploy_cluster.ClusterDeployer(plan, run_logger=RunLogger("t"))
    names = []

    def record(name, detail, function, required=True):
        names.append(name)

    deployer._step = record
    result = deployer.run()
    assert result["outcome"] == "succeeded", result["failure"]
    return names


def test_the_deploy_flow_skips_every_patroni_and_etcd_step(state_dir):
    names = step_names(plan_without_patroni())

    assert "Install Patroni and etcd packages" not in names
    assert "Configure and start etcd" not in names
    assert "Write Patroni configuration" not in names
    assert "Bootstrap Spock nodes with Patroni" not in names
    assert "Validate Patroni cluster" not in names
    assert names.index("Initialise PostgreSQL data directories") \
        < names.index("Start PostgreSQL servers") \
        < names.index("Create Spock extensions")


def test_the_deploy_flow_with_patroni_is_unchanged(state_dir):
    hosts = [Host(name="h0", address="10.0.1.10")]
    plan, _ = topology.plan_cluster(hosts, "pgedge", node_count=2)

    names = step_names(plan)

    assert "Bootstrap Spock nodes with Patroni" in names
    assert "Start PostgreSQL servers" not in names


# ---------------------------------------------------------------------------
# pg_instance: what Patroni's bootstrap would have done
# ---------------------------------------------------------------------------


def test_the_node_starts_with_the_same_gucs_patroni_would_have_set():
    plan = plan_without_patroni()
    node = plan.node("n2")

    settings = pg_instance.parameters(plan, node)

    for key, value in patroni_management.server_parameters(plan).items():
        assert settings[key] == value
    assert settings["port"] == node.pg_port
    assert settings["listen_addresses"] == "*"
    assert settings["wal_level"] == "logical"


def test_initialise_runs_initdb_with_the_password_and_writes_hba_and_pgpass():
    plan = plan_without_patroni()
    plan.db_password = "s3cret"
    node = plan.node("n1")
    executor = FakeExecutor()

    path = pg_instance.initialise(executor, plan, node)

    assert path == f"{node.data_dir}/postgresql.conf"
    initdb = next(c for c in executor.commands if "/initdb " in c)
    assert f"-D {node.data_dir}" in initdb and "--pwfile=" in initdb
    assert executor.written[f"{node.data_dir}.pwfile"] == "s3cret\n"
    assert executor.ran(f"rm -f {node.data_dir}.pwfile")
    assert executor.ran("postgresql.conf")          # the GUCs appended
    hba = executor.written[f"{node.data_dir}/pg_hba.conf"]
    assert "host replication postgres 10.0.1.10/32 scram-sha-256" in hba
    assert node.pgpass_file in executor.written


def test_start_and_stop_go_through_pg_ctl():
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor({" status": (False, "no server running")})

    message = pg_instance.start(executor, plan, node)

    assert "pg_ctl" in message
    assert any("pg_ctl -D" in c and "-w start" in c for c in executor.commands)

    pg_instance.stop(executor, plan, node)
    assert any("pg_ctl -D" in c and "stop" in c for c in executor.commands)


def test_start_creates_the_socket_directory_before_launching():
    # A source build has no package to create /var/run/postgresql, and it is
    # tmpfs a reboot clears; without this the postmaster FATALs on its socket
    # lock file. The directory must be made, owned by the db user, before start.
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor({" status": (False, "no server running")})

    pg_instance.start(executor, plan, node)

    assert executor.ran("mkdir -p /var/run/postgresql")
    assert executor.ran(f"chown {plan.db_user}:{plan.db_user} /var/run/postgresql")
    mkdir_at = next(i for i, c in enumerate(executor.commands)
                    if "mkdir -p /var/run/postgresql" in c)
    start_at = next(i for i, c in enumerate(executor.commands)
                    if "pg_ctl -D" in c and "-w start" in c)
    assert mkdir_at < start_at, "socket dir must be created before pg_ctl start"
    # /tmp always exists and is world-writable: the tool must not chown it.
    assert not executor.ran("chown") or not any(
        "chown" in c and c.rstrip().endswith("/tmp") for c in executor.commands)


def test_the_socket_dirs_guc_and_the_created_dirs_cannot_drift():
    # Both the GUC and the mkdir come from SOCKET_DIRS, so a change to one
    # cannot silently diverge from the other.
    plan = plan_without_patroni()
    settings = pg_instance.parameters(plan, plan.node("n1"))
    assert settings["unix_socket_directories"] == ",".join(pg_instance.SOCKET_DIRS)
    assert "/var/run/postgresql" in pg_instance.SOCKET_DIRS


def test_a_node_in_recovery_is_not_called_ready():
    plan = plan_without_patroni()
    executor = FakeExecutor({"pg_isready": (True, "accepting"),
                             "pg_is_in_recovery": (True, "t")})

    ok, detail = pg_instance.wait_for_primary(executor, plan, plan.node("n1"))

    assert not ok and "recovery" in detail


# ---------------------------------------------------------------------------
# service control and status
# ---------------------------------------------------------------------------


def test_service_control_drives_postgres_and_refuses_the_rest():
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor()

    assert cluster_services.default_component(plan) == "postgres"
    ok, message = cluster_services.start(executor, plan, node, "patroni")
    assert not ok and "without Patroni" in message
    ok, message = cluster_services.stop(executor, plan, node, "etcd")
    assert not ok and "without Patroni" in message

    ok, _ = cluster_services.restart(executor, plan, node, "postgres")
    assert ok and any("pg_ctl -D" in c and "restart" in c for c in executor.commands)
    ok, _ = cluster_services.reload(executor, plan, node, "postgres")
    assert ok and any("pg_ctl -D" in c and "reload" in c for c in executor.commands)
    assert not any("patronictl" in c for c in executor.commands)


def test_stop_reports_success_when_the_server_ends_up_down():
    """pg_ctl can exit non-zero (already stopped) or lose its reply to a flaky
    transport; a stop that left the server down is still a success."""
    plan = plan_without_patroni()
    node = plan.node("n1")
    # pg_ctl stop drops its reply, but the status probe shows nothing running.
    executor = FakeExecutor({"-w stop": (False, ""), " status": (False, "")})

    ok, message = cluster_services.stop(executor, plan, node, "postgres")

    assert ok, message


def test_stop_reports_failure_when_the_server_is_still_up():
    plan = plan_without_patroni()
    node = plan.node("n1")
    # stop failed and a postmaster is still answering: a real failure.
    executor = FakeExecutor({"-w stop": (False, "could not stop"),
                             " status": (True, "server running")})

    ok, _ = cluster_services.stop(executor, plan, node, "postgres")

    assert not ok


def test_restart_reports_success_when_a_lost_reply_left_the_server_up():
    """pg_ctl restart can lose its exit status to a flaky transport while the
    server is in fact up; the end state, not the exit code, is the truth."""
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor({"-w restart": (False, ""),
                             " status": (True, "server running"),
                             "pg_isready": (True, "accepting connections")})

    ok, message = cluster_services.restart(executor, plan, node, "postgres")

    assert ok, message
    # It did not try to start a server that was already up.
    assert not any("-w start" in c for c in executor.commands)


def test_restart_starts_the_node_when_the_restart_died_with_it_down():
    """A restart that stops the old postmaster then loses its reply can leave
    the node down; restart must bring it back, not report it offline."""
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor({"-w restart": (False, ""),
                             " status": (False, ""),
                             "pg_isready": (True, "")})

    ok, message = cluster_services.restart(executor, plan, node, "postgres")

    assert ok, message
    assert any("-w start" in c for c in executor.commands)


def test_restart_reports_failure_when_the_node_does_not_come_back():
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor({"-w restart": (False, "boom"),
                             " status": (False, ""),
                             "pg_isready": (False, "")})

    ok, message = cluster_services.restart(executor, plan, node, "postgres")

    assert not ok and "did not come back" in message


def test_switchover_and_enable_have_nothing_to_do():
    plan = plan_without_patroni()
    node = plan.node("n1")

    ok, message = cluster_services.switchover(FakeExecutor(), plan, node)
    assert not ok and "without Patroni" in message
    ok, message = cluster_services.enable(FakeExecutor(), plan, node)
    assert not ok and "pg_ctl" in message


def test_status_reports_the_postmaster_with_no_patroni_column():
    plan = plan_without_patroni()
    node = plan.node("n1")

    up = cluster_services.status(FakeExecutor(), plan, node)
    down = cluster_services.status(
        FakeExecutor({" status": (False, "no server")}), plan, node)

    assert up["patroni"]["active"] is None
    assert up["postgres"]["state"] == "running" and up["postgres"]["responding"]
    assert down["postgres"]["state"] == "stopped" and not down["postgres"]["responding"]


def test_guc_set_persists_through_alter_system_without_a_dcs():
    plan = plan_without_patroni()
    node = plan.node("n1")
    executor = FakeExecutor()

    ok, message, _ = db_operations.guc_set(executor, plan, node, "work_mem", "64MB")

    assert ok and "persists" in message
    assert any("ALTER SYSTEM SET work_mem" in c for c in executor.commands)
    assert not any("patronictl" in c for c in executor.commands)


# ---------------------------------------------------------------------------
# health and the failover suite
# ---------------------------------------------------------------------------


def test_the_snapshot_has_no_etcd_or_scopes_and_no_problem_about_them():
    plan = plan_without_patroni()

    class Pool:
        def for_host(self, name):
            return None

        def for_node(self, node):
            return None

    etcd = health.collect_etcd(Pool(), plan)
    scopes = health.collect_scopes(Pool(), plan)

    assert etcd["status"] == "ok" and etcd["deployed"] is False
    assert scopes == {}
    text = health.text_report({"cluster": "pgedge", "status": "ok",
                               "collected_at": "now", "nodes": [], "etcd": etcd,
                               "problems": []})
    assert "not deployed" in text and "pg_ctl" in text


def test_a_down_node_is_told_nothing_will_restart_it():
    plan = plan_without_patroni()
    executor = FakeExecutor({"pg_isready": (False, "no response")})

    entry = health.collect_node(executor, plan, plan.node("n1"))

    assert entry["status"] == "down"
    assert any("nothing restarts it" in p for p in entry["problems"])
    assert not executor.ran("8008")                 # no REST API asked


def test_the_failover_suite_declines_without_patroni():
    plan = plan_without_patroni()
    suite = failover.FailoverSuite()

    missing = suite.missing_requirements(FakeExecutor(), plan, plan.node("n1"))

    assert any("without it" in m for m in missing)
