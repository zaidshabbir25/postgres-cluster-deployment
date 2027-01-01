#!/usr/bin/env python3
"""check_updates and `<component> upgrade`.

Two questions, asked differently for a packaged and a source-built component:
what version is installed, and what version is available. These tests pin the
version arithmetic, the per-component probes, and the check/upgrade drivers that
sit on top — all against a FakeExecutor, so no machine is touched.
"""

import pytest

from aspects import component_updates as cu
from aspects import pg_extensions, state
from aspects.cluster_model import ClusterPlan, Host, Node, ROLE_SPOCK
from deployment import component_updates as driver
from deployment import node_access
from tests.conftest import FakeExecutor


def _node(name, port=5432):
    return Node(name=name, role=ROLE_SPOCK, host="local", address="10.0.1.10",
                pg_port=port, restapi_port=8008,
                data_dir=f"/var/lib/pgedge/{name}", scope=f"pgedge-{name}",
                config_file=f"/etc/patroni/{name}.yml", pgpass_file="/p",
                bin_dir="/usr/pgsql-17/bin")


def _plan(mode="packages", extensions="pgedge-lolor:source@v1.0.0,pgedge-ace"):
    host = Host(name="local", address="10.0.1.10")
    host.family = "rhel"
    plan = ClusterPlan(cluster_name="pgedge", pg_major="17", pg_version="17.4",
                       spock_major="60", deploy_mode=mode, hosts=[host])
    plan.nodes = [_node("n1"), _node("n2", 5433)]
    plan.pg_extensions = pg_extensions.parse(extensions, default_mode=mode)
    return plan


# ---------------------------------------------------------------------------
# version arithmetic
# ---------------------------------------------------------------------------


def test_newer_is_strict_and_tolerant_of_packaging_noise():
    assert cu.is_newer("6.0.3", "6.0.1")
    assert not cu.is_newer("6.0.1", "6.0.3")
    assert not cu.is_newer("6.0.3", "6.0.3")
    # A git tag, an RPM and a DEB spelling of the same release are equal.
    assert not cu.is_newer("v6.0.3", "6.0.3-1.el9")
    assert not cu.is_newer("6.0.3~1.jammy", "6.0.3")


def test_a_pre_release_sorts_below_its_final():
    assert cu.version_tuple("6.0.3-rc1") < cu.version_tuple("6.0.3")
    assert cu.is_newer("2.0.1", "2.0.1-beta2")
    assert cu.is_newer("17.11", "17.4")


def test_an_unknown_side_is_never_an_upgrade():
    assert not cu.is_newer("", "6.0.1")
    assert not cu.is_newer("6.0.3", "")


# ---------------------------------------------------------------------------
# what a cluster is made of
# ---------------------------------------------------------------------------


def test_components_are_server_spock_then_the_add_ons():
    components = cu.components_of(_plan())
    by_key = {c.key: c for c in components}

    assert [c.key for c in components] == ["postgresql", "spock", "lolor", "ace"]
    assert by_key["spock"].package_name == "pgedge-spock60_17"
    assert by_key["postgresql"].package_name == "pgedge-postgresql17"
    # The add-on keeps the mode its selection pinned, not the cluster's.
    assert by_key["lolor"].mode == "source"
    assert by_key["ace"].mode == "packages"
    assert by_key["ace"].kind == cu.KIND_TOOL


def test_find_accepts_the_pgedge_prefix_and_pg_alias():
    plan = _plan()
    assert cu.find(plan, "pgedge-lolor").key == "lolor"
    assert cu.find(plan, "pg").key == "postgresql"
    assert cu.find(plan, "spock").key == "spock"
    assert cu.find(plan, "frobnicate") is None


# ---------------------------------------------------------------------------
# latest-available probes
# ---------------------------------------------------------------------------


def test_latest_package_version_picks_the_highest_candidate_rhel():
    out = ("Available Packages\n"
           "pgedge-spock60_17.x86_64   6.0.1-1.el9   pgedge\n"
           "pgedge-spock60_17.x86_64   6.0.3-1.el9   pgedge\n")
    executor = FakeExecutor({"showduplicates list pgedge-spock60_17": (True, out)})

    assert cu.latest_package_version(executor, "rhel",
                                     "pgedge-spock60_17") == "6.0.3-1.el9"


def test_latest_package_version_parses_apt_madison():
    out = (" pgedge-postgresql-17-lolor | 2.0.0-1.jammy | https://x Packages\n"
           " pgedge-postgresql-17-lolor | 2.0.2-1.jammy | https://x Packages\n")
    executor = FakeExecutor({"madison": (True, out)})

    assert cu.latest_package_version(executor, "deb",
                                     "pgedge-postgresql-17-lolor") == "2.0.2-1.jammy"


def test_latest_github_tag_picks_the_highest_version_tag():
    out = (
        "abc\trefs/tags/v1.0.0\n"
        "def\trefs/tags/v1.2.0\n"
        "ghi\trefs/tags/v1.1.0\n"
        "jkl\trefs/tags/nightly\n"          # not a version — ignored
    )
    executor = FakeExecutor({"ls-remote --tags": (True, out)})

    tag, version = cu.latest_github_tag(executor, "https://x/lolor.git")
    assert (tag, version) == ("v1.2.0", "1.2.0")


# ---------------------------------------------------------------------------
# installed + latest, per component
# ---------------------------------------------------------------------------


def test_installed_version_of_a_packaged_component_is_the_package_version():
    plan = _plan()
    spock = cu.find(plan, "spock")
    executor = FakeExecutor({"pgedge-spock60_17": (True, "6.0.1-1.el9")})

    assert cu.installed_version(executor, plan, spock,
                                node=plan.node("n1")) == "6.0.1-1.el9"


def test_installed_version_of_a_source_extension_is_its_extversion():
    plan = _plan()
    lolor = cu.find(plan, "lolor")
    executor = FakeExecutor({"extversion FROM pg_extension": (True, "1.0.0")})

    assert cu.installed_version(executor, plan, lolor,
                                node=plan.node("n1")) == "1.0.0"


def test_latest_for_a_source_built_server_is_left_to_the_operator():
    plan = _plan(mode="source", extensions="none")
    server = cu.find(plan, "postgresql")
    version, ref = cu.latest_version(FakeExecutor(), plan, server,
                                     node=plan.node("n1"))

    assert (version, ref) == ("", "")


# ---------------------------------------------------------------------------
# the check driver
# ---------------------------------------------------------------------------


def _patch_pool(monkeypatch, executor):
    monkeypatch.setattr(node_access, "executor_pool",
                        lambda plan, run_logger=None: (lambda target: executor, {}))


def _patch_state(monkeypatch, plan):
    monkeypatch.setattr(state, "load", lambda *a, **k: (plan, {}))
    monkeypatch.setattr(state, "resolve_password", lambda *a, **k: "")


def _check_executor():
    # Candidate listings first, so the installed-version query (which lacks
    # "list ") falls through to its own package-named reply.
    return FakeExecutor({
        "list pgedge-postgresql17": (True, "p\npgedge-postgresql17 17.6-1.el9 r\n"),
        "list pgedge-spock60_17": (True, "p\npgedge-spock60_17 6.0.3-1.el9 r\n"),
        "list pgedge-ace": (True, "p\npgedge-ace 1.0.0-1.el9 r\n"),
        "pgedge-postgresql17": (True, "17.4-1.el9"),
        "pgedge-spock60_17": (True, "6.0.1-1.el9"),
        "pgedge-ace": (True, "1.0.0-1.el9"),
        "ls-remote --tags": (True, "a\trefs/tags/v1.1.0\nb\trefs/tags/v1.0.0\n"),
        "extversion FROM pg_extension": (True, "1.0.0"),
    })


def test_check_reports_an_update_where_the_latest_is_newer(monkeypatch):
    plan = _plan()
    _patch_state(monkeypatch, plan)
    _patch_pool(monkeypatch, _check_executor())

    result = driver.check("pgedge")

    updates = {r["label"]: r for r in result["updates"]}
    # PostgreSQL 17.4 -> 17.6, spock 6.0.1 -> 6.0.3, lolor 1.0.0 -> 1.1.0.
    assert set(updates) == {"PostgreSQL", "spock60", "lolor"}
    assert updates["lolor"]["ref"] == "v1.1.0"       # the tag to build
    ace = next(r for r in result["rows"] if r["label"] == "ace")
    assert not ace["update"]                          # 1.0.0 == 1.0.0


def test_format_updates_tabulates_and_names_the_upgrade_command(monkeypatch):
    plan = _plan()
    _patch_state(monkeypatch, plan)
    _patch_pool(monkeypatch, _check_executor())

    text = driver.format_updates(driver.check("pgedge"))

    assert "Installed version" in text and "Latest version" in text
    assert "update available" in text
    assert "./pg_deploy_cluster.sh" in text and "upgrade" in text


# ---------------------------------------------------------------------------
# the upgrade driver
# ---------------------------------------------------------------------------


def test_upgrading_a_packaged_component_runs_the_package_manager(monkeypatch):
    plan = _plan()
    _patch_state(monkeypatch, plan)
    executor = FakeExecutor()
    _patch_pool(monkeypatch, executor)

    result = driver.upgrade("pgedge", "spock")

    assert result["outcome"] == "succeeded"
    assert any("dnf upgrade -y pgedge-spock60_17" in c for c in executor.commands)
    steps = "\n".join(result["next_steps"])
    assert "ALTER EXTENSION spock UPDATE" in steps     # advice only, not run
    assert not any("ALTER EXTENSION" in c for c in executor.commands)


def test_upgrading_a_source_add_on_builds_the_newest_tag_and_records_it(monkeypatch):
    plan = _plan()
    _patch_state(monkeypatch, plan)
    executor = FakeExecutor({"ls-remote --tags":
                             (True, "a\trefs/tags/v1.1.0\nb\trefs/tags/v1.0.0\n")})
    _patch_pool(monkeypatch, executor)

    built = []
    monkeypatch.setattr(pg_extensions, "build_on_host",
                        lambda ex, pl, host, sel, run_logger=None: built.append(
                            (host.name, sel[0]["ref"])))
    saved = {}
    monkeypatch.setattr(state, "save",
                        lambda pl, extra=None: saved.update(plan=pl, extra=extra))

    result = driver.upgrade("pgedge", "lolor")

    assert result["outcome"] == "succeeded"
    assert built == [("local", "v1.1.0")]
    recorded = {i["name"]: i for i in saved["plan"].pg_extensions}
    assert recorded["lolor"]["ref"] == "v1.1.0" and recorded["lolor"]["mode"] == "source"
    assert "ALTER EXTENSION lolor UPDATE" in "\n".join(result["next_steps"])


def test_upgrading_an_unknown_component_fails_cleanly(monkeypatch):
    plan = _plan()
    _patch_state(monkeypatch, plan)
    _patch_pool(monkeypatch, FakeExecutor())

    result = driver.upgrade("pgedge", "frobnicate")

    assert result["outcome"] == "failed"
    assert "frobnicate" in result["failure"]
