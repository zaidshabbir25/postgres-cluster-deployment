#!/usr/bin/env python3
"""The data root belongs to the database user, whatever pgedge-ace says.

The package ships /var/lib/pgedge as its own. Patroni then refuses to start
PostgreSQL, but only at the next restart, so a cluster looks healthy until the
failover that needed it.
"""

import inspect

import pytest

from aspects import (data_root, failover_callback, patroni_management,
                     pg_instance)
from aspects.cluster_model import Host
from deployment import (add_component, cleanup, component_updates,
                        node_access)
from tests.conftest import FakeExecutor


@pytest.fixture
def plan(plan_factory):
    plan, _ = plan_factory(
        hosts=[Host(name="local", address="localhost", local=True)],
        node_count=2)
    plan.db_password = "secret"
    for node in plan.nodes:
        node.bin_dir = "/usr/pgsql-17/bin"
    return plan


def test_claiming_leaves_what_is_inside_alone():
    """ACE's service runs as pgedge and writes to its own subdirectory."""
    executor = FakeExecutor()

    data_root.claim(executor, "/var/lib/pgedge", "postgres")

    assert "chown postgres:postgres /var/lib/pgedge" in executor.commands
    assert not executor.ran("chown -R")


def test_a_rule_restores_the_owner_after_a_manual_package_upgrade():
    executor = FakeExecutor()

    data_root.claim(executor, "/data/pg", "dbadmin")

    rule = [line for line in
            executor.written[data_root.TMPFILES_RULE].splitlines()
            if not line.startswith("#")]
    assert rule == ['z "/data/pg" - dbadmin dbadmin -']


def test_configuring_a_node_never_takes_the_whole_data_root(plan):
    executor = FakeExecutor()
    node = plan.nodes[0]
    parent = data_root.parent_of(node)

    patroni_management.write_config(executor, plan, node)

    recursive = [c for c in executor.commands if "chown -R" in c]
    assert recursive and all(c.endswith(node.data_dir) for c in recursive)
    assert f"chown {plan.db_user}:{plan.db_user} {parent}" in executor.commands
    assert data_root.TMPFILES_RULE in executor.written


def test_every_package_operation_takes_the_data_root_back():
    for function in (add_component.add,
                     component_updates._upgrade_packages,
                     node_access._package_action,
                     pg_instance.initialise):
        assert "data_root.claim(" in inspect.getsource(function), function


def test_upgrading_packages_takes_the_data_root_back(plan, monkeypatch):
    executor = FakeExecutor()
    plan.hosts[0].family = "rhel"
    monkeypatch.setattr(node_access.state, "load", lambda *a, **k: (plan, {}))
    monkeypatch.setattr(node_access.state, "resolve_password",
                        lambda *a, **k: "secret")
    monkeypatch.setattr(node_access, "executor_pool",
                        lambda *a, **k: (lambda host: executor, {}))

    node_access.package_upgrade("pgedge", packages="pgedge-ace")

    upgrade = next(i for i, c in enumerate(executor.commands)
                   if "dnf upgrade -y pgedge-ace" in c)
    chown = next(i for i, c in enumerate(executor.commands)
                 if c.startswith("chown") and c.endswith(plan.data_root))
    assert upgrade < chown


def test_the_callback_log_does_not_depend_on_who_owns_its_directory(plan):
    """The callback exits if it cannot open its log, and pgedge packages own
    /var/log/pgedge."""
    executor = FakeExecutor()
    node = plan.nodes[0]

    failover_callback.install(executor, plan, node)

    log = failover_callback.log_path(node.name)
    assert any(f"touch {log}" in c and c.endswith(f" {log}")
               for c in executor.commands)


def test_cleanup_removes_the_rule():
    assert data_root.TMPFILES_RULE in cleanup.CONFIG_PATHS
