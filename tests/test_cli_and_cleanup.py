#!/usr/bin/env python3
"""The command layer: what each flag dispatches to, and what it refuses."""

import types

import pytest

from deployment import add_node, add_standby, cleanup, ops_cli
from deployment.cli import build_parser


def node_add_args(**overrides):
    args = dict(cluster=None, db_password=None, inventory=None, host=None,
                name="n3", source=None, role="leader", leader=None,
                pg_version="", spock_major="", spock_branch="",
                sync_mode=None, sync_count=None, sync_strict=False,
                skip_verify=False)
    args.update(overrides)
    return types.SimpleNamespace(**args)


@pytest.fixture
def dispatched(monkeypatch):
    """Capture which add path ran, without running it."""
    calls = []

    def record(name):
        def fake(**kwargs):
            calls.append((name, kwargs))
            return {"outcome": "succeeded", "log_dir": "/tmp/run"}
        return fake

    monkeypatch.setattr(add_node, "add", record("add_node"))
    monkeypatch.setattr(add_standby, "add", record("add_standby"))
    monkeypatch.setattr(ops_cli, "_write_report", lambda *a, **k: None)
    monkeypatch.setattr(ops_cli.state, "latest_cluster", lambda: "pgedge")
    return calls


# ---------------------------------------------------------------------------
# node add
# ---------------------------------------------------------------------------


def test_a_leader_goes_to_add_node_with_its_versions(dispatched):
    code = ops_cli.cmd_node_add(node_add_args(pg_version="18.2",
                                              spock_major="60",
                                              spock_branch="main"))

    assert code == 0
    name, kwargs = dispatched[0]
    assert name == "add_node"
    assert kwargs["pg_version"] == "18.2"
    assert kwargs["spock_major"] == "60"
    assert kwargs["spock_branch"] == "main"


def test_a_standby_goes_to_add_standby(dispatched):
    code = ops_cli.cmd_node_add(node_add_args(role="standby", leader="n1",
                                              host="node-d"))

    assert code == 0
    name, kwargs = dispatched[0]
    assert name == "add_standby"
    assert kwargs["leader_name"] == "n1"
    assert kwargs["host_name"] == "node-d"


def test_a_standby_needs_a_leader(dispatched):
    assert ops_cli.cmd_node_add(node_add_args(role="standby")) == 2
    assert dispatched == []


def test_a_leader_may_not_take_a_leader(dispatched):
    assert ops_cli.cmd_node_add(node_add_args(leader="n1")) == 2
    assert dispatched == []


@pytest.mark.parametrize("field", ["pg_version", "spock_major", "spock_branch"])
def test_a_standby_takes_no_version_flags(dispatched, field):
    """A physical replica runs exactly what its leader runs."""
    args = node_add_args(role="standby", leader="n1", **{field: "60"})

    assert ops_cli.cmd_node_add(args) == 2
    assert dispatched == []


def test_an_unknown_role_is_refused(dispatched):
    assert ops_cli.cmd_node_add(node_add_args(role="witness")) == 2


def test_a_failed_add_becomes_a_non_zero_exit(monkeypatch):
    monkeypatch.setattr(ops_cli.state, "latest_cluster", lambda: "pgedge")
    monkeypatch.setattr(add_node, "add", lambda **kwargs: {
        "outcome": "failed", "failure": "boom", "log_dir": "/tmp/run"})

    assert ops_cli.cmd_node_add(node_add_args()) == 1


def test_no_cluster_at_all_is_reported_once(monkeypatch, capsys):
    monkeypatch.setattr(ops_cli.state, "latest_cluster", lambda: None)

    assert ops_cli.cmd_node_add(node_add_args()) == 1
    assert capsys.readouterr().err.count("No deployed clusters") == 1


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------


def test_node_add_accepts_the_documented_flags():
    parser = build_parser()

    args = parser.parse_args(["node", "add", "--name", "n3", "--role", "standby",
                              "--leader", "n1", "--host", "node-d",
                              "--pg-version", "18.2", "--spock-major", "60",
                              "--spock-branch", "main"])

    assert (args.name, args.role, args.leader) == ("n3", "standby", "n1")
    assert (args.pg_version, args.spock_major, args.spock_branch) == \
        ("18.2", "60", "main")


def test_spock_major_is_constrained():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["node", "add", "--spock-major", "70"])


def test_cleanup_is_its_own_command():
    args = build_parser().parse_args(["cleanup", "--purge", "--yes",
                                      "--inventory", "inv.json"])

    assert (args.purge, args.yes, args.inventory) == (True, True, "inv.json")


def test_plan_and_deploy_take_the_placement_flags():
    parser = build_parser()

    plan = parser.parse_args(["plan", "--nodes", "3", "--base-port", "6432",
                              "--base-restapi-port", "8108"])
    deploy = parser.parse_args(["deploy", "--mode", "source",
                                "--pg-version", "17.11", "--clean"])

    assert (plan.nodes, plan.base_port, plan.base_restapi_port) == (3, 6432, 8108)
    assert (deploy.mode, deploy.pg_version, deploy.clean) == ("source", "17.11", True)


# ---------------------------------------------------------------------------
# host cleanup
# ---------------------------------------------------------------------------


def test_wipe_hosts_removes_every_patroni_unit_it_finds(monkeypatch, tmp_path):
    """It works from the inventory: a failed deploy leaves state nothing knows."""
    from conftest import FakeExecutor
    from aspects.cluster_model import Host

    executor = FakeExecutor({
        "list-unit-files": (True, "patroni-n1.service\npatroni-n2s1.service\n"),
        # The post-cleanup check confirms the host is clean (sentinel, no paths).
        "__checked__": (True, "__checked__"),
    })
    monkeypatch.setattr(cleanup, "build_executor", lambda *a, **k: executor)
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: [])

    result = cleanup.wipe_hosts([Host(name="local", address="localhost", local=True)],
                                data_root="/var/lib/pgedge")

    assert result["outcome"] == "succeeded"
    assert executor.ran("systemctl disable --now patroni-n1.service")
    assert executor.ran("systemctl disable --now patroni-n2s1.service")
    assert executor.ran("rm -rf /var/lib/pgedge")
    assert executor.ran("rm -rf /etc/patroni")
    assert executor.ran("pkill -f '[/]etc/patroni/'")


def test_wipe_hosts_survives_an_unreachable_host(monkeypatch):
    from aspects.cluster_model import Host

    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(cleanup, "build_executor", refuse)
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: [])

    result = cleanup.wipe_hosts([Host(name="gone", address="10.0.0.9")])

    assert result["outcome"] == "failed"
    assert "gone" in result["unreachable"]


def test_wipe_hosts_forgets_state_describing_only_those_hosts(monkeypatch):
    from conftest import FakeExecutor
    from aspects.cluster_model import ClusterPlan, Host

    host = Host(name="local", address="localhost", local=True)
    plan = ClusterPlan(cluster_name="pgedge", hosts=[host])
    deleted = []
    monkeypatch.setattr(cleanup, "build_executor",
                        lambda *a, **k: FakeExecutor({"__checked__": (True, "__checked__")}))
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: ["pgedge"])
    monkeypatch.setattr(cleanup.state, "load", lambda name: (plan, {}))
    monkeypatch.setattr(cleanup.state, "delete", lambda name: deleted.append(name))

    result = cleanup.wipe_hosts([host])

    assert deleted == ["pgedge"]
    assert result["clusters_forgotten"] == ["pgedge"]


def test_wipe_hosts_keeps_state_that_spans_other_hosts(monkeypatch):
    from conftest import FakeExecutor
    from aspects.cluster_model import ClusterPlan, Host

    here = Host(name="a", address="10.0.1.11")
    elsewhere = Host(name="b", address="10.0.1.12")
    plan = ClusterPlan(cluster_name="pgedge", hosts=[here, elsewhere])
    deleted = []
    monkeypatch.setattr(cleanup, "build_executor",
                        lambda *a, **k: FakeExecutor({"__checked__": (True, "__checked__")}))
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: ["pgedge"])
    monkeypatch.setattr(cleanup.state, "load", lambda name: (plan, {}))
    monkeypatch.setattr(cleanup.state, "delete", lambda name: deleted.append(name))

    cleanup.wipe_hosts([here])

    assert deleted == []


def test_wipe_hosts_keeps_state_when_a_removal_did_not_complete(monkeypatch):
    """A `rm -rf` whose reply the transport lost may never have run. The host
    is not called clean and its state — the only record it holds data — stays."""
    from conftest import FakeExecutor
    from aspects.cluster_model import ClusterPlan, Host

    host = Host(name="local", address="localhost", local=True)
    plan = ClusterPlan(cluster_name="pgedge", hosts=[host])
    deleted = []
    # The verification runs but finds the data root still present.
    executor = FakeExecutor({"__checked__": (True, "/var/lib/pgedge\n__checked__")})
    monkeypatch.setattr(cleanup, "build_executor", lambda *a, **k: executor)
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: ["pgedge"])
    monkeypatch.setattr(cleanup.state, "load", lambda name: (plan, {}))
    monkeypatch.setattr(cleanup.state, "delete", lambda name: deleted.append(name))

    result = cleanup.wipe_hosts([host], data_root="/var/lib/pgedge")

    assert result["outcome"] == "failed"
    assert "local" in result["unreachable"]
    assert "still present" in result["unreachable"]["local"]
    assert deleted == []


def test_wipe_hosts_keeps_state_when_the_check_reply_is_lost(monkeypatch):
    """If the verification itself cannot complete, the host is unknown, not
    clean: state is kept rather than deleting the record of unremoved data."""
    from conftest import FakeExecutor
    from aspects.cluster_model import ClusterPlan, Host

    host = Host(name="local", address="localhost", local=True)
    plan = ClusterPlan(cluster_name="pgedge", hosts=[host])
    deleted = []
    # The check's own reply is lost: not ok, and no sentinel.
    executor = FakeExecutor({"__checked__": (False, "")})
    monkeypatch.setattr(cleanup, "build_executor", lambda *a, **k: executor)
    monkeypatch.setattr(cleanup.state, "list_clusters", lambda: ["pgedge"])
    monkeypatch.setattr(cleanup.state, "load", lambda name: (plan, {}))
    monkeypatch.setattr(cleanup.state, "delete", lambda name: deleted.append(name))

    result = cleanup.wipe_hosts([host], data_root="/var/lib/pgedge")

    assert result["outcome"] == "failed"
    assert "could not confirm" in result["unreachable"]["local"]
    assert deleted == []


def test_cleanup_asks_before_wiping(monkeypatch, capsys, inventory_file):
    from deployment import cli

    path = inventory_file([{"name": "local", "host": "localhost", "local": True}])
    called = []
    monkeypatch.setattr(cleanup, "wipe_hosts",
                        lambda *a, **k: called.append(True) or {"outcome": "succeeded",
                                                                "unreachable": {}})
    monkeypatch.setattr("builtins.input", lambda *a: "no")

    code = cli.cmd_cleanup(types.SimpleNamespace(
        inventory=str(path), data_root=None, db_user=None, purge=False, yes=False))

    assert code == 0
    assert called == []
    assert "Aborted" in capsys.readouterr().out


def test_cleanup_proceeds_on_confirmation(monkeypatch, inventory_file):
    from deployment import cli

    path = inventory_file([{"name": "local", "host": "localhost", "local": True}])
    called = []
    monkeypatch.setattr(cleanup, "wipe_hosts",
                        lambda *a, **k: called.append(k) or {"outcome": "succeeded",
                                                             "unreachable": {}})
    monkeypatch.setattr("builtins.input", lambda *a: "wipe")

    code = cli.cmd_cleanup(types.SimpleNamespace(
        inventory=str(path), data_root=None, db_user=None, purge=True, yes=False))

    assert code == 0
    assert called[0]["purge_packages"] is True


def test_cleanup_skips_the_prompt_with_yes(monkeypatch, inventory_file):
    from deployment import cli

    path = inventory_file([{"name": "local", "host": "localhost", "local": True}])
    monkeypatch.setattr(cleanup, "wipe_hosts",
                        lambda *a, **k: {"outcome": "succeeded", "unreachable": {}})
    monkeypatch.setattr("builtins.input", lambda *a: (_ for _ in ()).throw(
        AssertionError("should not ask")))

    assert cli.cmd_cleanup(types.SimpleNamespace(
        inventory=str(path), data_root=None, db_user=None,
        purge=False, yes=True)) == 0


# ---------------------------------------------------------------------------
# a broken host must not take the others with it
# ---------------------------------------------------------------------------


def test_a_host_that_wedges_mid_scrub_does_not_stop_the_rest(monkeypatch, tmp_path):
    """Cleanup is what you reach for when things are already broken, so the
    one host that is broken must not end the run — the others still need
    clearing. This used to escape as a TimeoutError traceback."""
    from aspects.cluster_model import Host
    from deployment import cleanup as cleanup_module
    from tests.conftest import FakeExecutor

    class Wedged(FakeExecutor):
        def try_run(self, command, **kwargs):
            if "list-unit-files" in command:
                raise TimeoutError("[bad] timed out after 60s: systemctl")
            return super().try_run(command, **kwargs)

    made = {}

    def build(config, run_logger=None):
        executor = (Wedged() if config["name"] == "bad"
                    else FakeExecutor({"__checked__": (True, "__checked__")}))
        made[config["name"]] = executor
        return executor

    monkeypatch.setattr(cleanup_module, "build_executor", build)
    monkeypatch.setattr(cleanup_module.state, "list_clusters", lambda: [])

    result = cleanup_module.wipe_hosts(
        [Host(name="bad", address="10.0.0.1"),
         Host(name="good", address="10.0.0.2")],
        data_root=str(tmp_path),
    )

    assert "good" in result["cleaned"], "the healthy host was still cleaned"
    assert "bad" in result["unreachable"]
    assert made["good"].commands, "the healthy host was actually touched"


def test_the_probes_do_not_wait_the_full_build_timeout():
    """The default is sized for compiling PostgreSQL. A host that cannot
    answer systemctl in a minute is one to report rather than wait on."""
    from deployment import cleanup as cleanup_module

    assert cleanup_module.PROBE_TIMEOUT <= 120


# ---------------------------------------------------------------------------
# service status
# ---------------------------------------------------------------------------


def service_args(**overrides):
    args = dict(service_action="status", node=None, json=False,
                cluster=None, db_password=None, inventory=None)
    args.update(overrides)
    return types.SimpleNamespace(**args)


@pytest.fixture
def service_cluster(monkeypatch, plan_factory):
    """cmd_service against a three-node plan, with nothing contacted."""
    plan, _ = plan_factory(node_count=3)
    monkeypatch.setattr(ops_cli, "_load", lambda args: (plan, {}))
    monkeypatch.setattr(ops_cli, "_with_pool",
                        lambda plan, handler: handler(lambda node: None))
    monkeypatch.setattr(
        ops_cli.cluster_services, "status",
        lambda executor, plan, node, host=None: {
            "node": node.name, "host": node.host,
            "patroni": {"active": True, "enabled": "enabled"},
            "postgres": {"role": "primary", "state": "running"},
        })
    return plan


def test_service_status_reports_every_node_by_default(service_cluster, capsys):
    assert ops_cli.cmd_service(service_args()) == 0

    printed = capsys.readouterr().out
    assert "n1" in printed and "n2" in printed and "n3" in printed


def test_service_status_honours_the_node_it_was_given(service_cluster, capsys):
    """--node is accepted on every other service action, so a status that
    ignored it would be the one place the flag lied."""
    assert ops_cli.cmd_service(service_args(node="n2")) == 0

    printed = capsys.readouterr().out
    assert "n2" in printed
    assert "n1" not in printed and "n3" not in printed


def test_service_status_for_an_unknown_node_lists_the_real_ones(service_cluster,
                                                                capsys):
    code = ops_cli.cmd_service(service_args(node="n9"))

    assert code == ops_cli.EXIT_USAGE
    assert "n1" in capsys.readouterr().err
