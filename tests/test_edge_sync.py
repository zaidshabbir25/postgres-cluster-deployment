#!/usr/bin/env python3
"""Synchronous commit between Spock edge nodes (the "Edge Nodes — Sync" shape).

Unlike plain synchronous replication, which Patroni owns and points at a
physical standby, edge-sync makes a node wait for a *peer* before committing.
The framework writes synchronous_standby_names itself for those scopes, so the
two things this suite pins are: the right names end up in the GUC, and Patroni
is NOT also told to manage it (the two cannot both drive that one setting).
"""

import pytest

from aspects import patroni_management as pm
from aspects import topology_presets as tp
from aspects.cluster_model import Host
from deployment import topology


def _hosts(n=3):
    return [Host(name=chr(ord("a") + i), address=f"10.0.2.{11 + i}")
            for i in range(n)]


def _params(plan, node_name):
    cfg = pm.build_config(plan, plan.node(node_name))
    return cfg, cfg["bootstrap"]["dcs"]["postgresql"]["parameters"]


# --- the plan carries the fields --------------------------------------

def test_plan_cluster_records_edge_sync():
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3,
                                    edge_sync="on", edge_sync_count=2)
    assert plan.edge_sync == "on"
    assert plan.edge_sync_count == 2


def test_edge_sync_defaults_off():
    plan, _ = topology.plan_cluster(_hosts(2), "pgedge", 2)
    assert plan.edge_sync == "off"


# --- the GUC the framework writes -------------------------------------

def test_edge_sync_names_the_peers_not_the_standby_only():
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3, edge_sync="on")
    _cfg, params = _params(plan, "n1")
    ssn = params["synchronous_standby_names"]
    # A commit on n1 waits on the walsenders feeding its peers' apply workers:
    # those connect as sub_<provider>_<subscriber> with n1 the provider.
    assert "sub_n1_n2" in ssn and "sub_n1_n3" in ssn
    assert params["spock.synchronous_commit"] == "on"


def test_edge_sync_folds_standby_into_the_same_quorum():
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3,
                                    standby_of=["n1"], edge_sync="on")
    _cfg, params = _params(plan, "n1")
    ssn = params["synchronous_standby_names"]
    assert ssn == "ANY 1 (n1s1, sub_n1_n2, sub_n1_n3)"


def test_edge_sync_disables_patroni_managed_sync():
    """Patroni rejects a hand-written synchronous_standby_names while it manages
    one, so an edge-sync scope must not carry Patroni's synchronous_mode."""
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3, standby_of=["n1"],
                                    synchronous_mode="on", edge_sync="on")
    cfg, params = _params(plan, "n1")
    assert "synchronous_mode" not in cfg["bootstrap"]["dcs"]
    assert "synchronous_standby_names" in params


def test_edge_sync_count_clamped_to_members():
    # Two nodes, no standby: n1 has exactly one peer, so ANY 5 is impossible
    # and must clamp to 1 rather than produce a GUC Postgres can never satisfy.
    plan, _ = topology.plan_cluster(_hosts(2), "pgedge", 2,
                                    edge_sync="on", edge_sync_count=5)
    _cfg, params = _params(plan, "n1")
    assert params["synchronous_standby_names"] == "ANY 1 (sub_n1_n2)"


# --- old behaviour is untouched when edge-sync is off -----------------

def test_edge_sync_off_keeps_patroni_sync():
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3, standby_of=["n1"],
                                    synchronous_mode="on", edge_sync="off")
    cfg, params = _params(plan, "n1")
    assert cfg["bootstrap"]["dcs"].get("synchronous_mode") == "on"
    assert "synchronous_standby_names" not in params
    assert "spock.synchronous_commit" not in params


def test_edge_sync_off_writes_nothing_extra():
    plan, _ = topology.plan_cluster(_hosts(2), "pgedge", 2, edge_sync="off")
    _cfg, params = _params(plan, "n1")
    assert "synchronous_standby_names" not in params


# --- helpers ----------------------------------------------------------

def test_edge_sync_enabled_needs_a_peer():
    one, _ = topology.plan_cluster(_hosts(1), "pgedge", 1, edge_sync="on")
    assert pm.edge_sync_enabled(one, one.node("n1")) is False
    two, _ = topology.plan_cluster(_hosts(2), "pgedge", 2, edge_sync="on")
    assert pm.edge_sync_enabled(two, two.node("n1")) is True


def test_edge_sync_members_order_standby_then_peers():
    plan, _ = topology.plan_cluster(_hosts(3), "pgedge", 3,
                                    standby_of=["n2"], edge_sync="on")
    assert pm.edge_sync_members(plan, plan.node("n2")) == [
        "n2s1", "sub_n2_n1", "sub_n2_n3"]


# --- warnings ---------------------------------------------------------

def test_edge_sync_warns_it_overrides_patroni_sync():
    _plan, warns = topology.plan_cluster(_hosts(3), "pgedge", 3,
                                         standby_of=["n1"],
                                         synchronous_mode="on", edge_sync="on")
    assert any("synchronous_mode" in w and "disabled" in w for w in warns)


def test_edge_sync_warns_about_blocking():
    _plan, warns = topology.plan_cluster(_hosts(3), "pgedge", 3, edge_sync="on",
                                         edge_sync_count=2)
    assert any("ANY 2" in w and "block" in w for w in warns)


# --- topology-preset validation ---------------------------------------

def test_preset_edge_sync_on_rejects_single_node():
    with pytest.raises(tp.TopologyError):
        tp.validate("x", {"node_count": 1, "edge_sync": "on"})


def test_preset_rejects_bad_edge_sync_value():
    with pytest.raises(tp.TopologyError):
        tp.validate("x", {"node_count": 3, "edge_sync": "maybe"})


def test_preset_rejects_bad_edge_sync_count():
    with pytest.raises(tp.TopologyError):
        tp.validate("x", {"node_count": 3, "edge_sync": "on",
                          "edge_sync_count": 0})


def test_shipped_edge_sync_preset_loads():
    d = tp.get("3-node-edge-sync")
    assert d["edge_sync"] == "on"
    assert d["node_count"] == 3
    assert "--edge-sync" in tp.to_flags(d)
