#!/usr/bin/env python3
"""Spock: which zodan script a node gets, and how the join is judged."""

import pytest

from aspects import pg_server_management, repositories, spock_management as sm
from aspects.cluster_model import Node

from conftest import FakeExecutor, RecordingLogger


@pytest.fixture(autouse=True)
def no_real_psql(monkeypatch):
    """psql_file is exercised elsewhere; here it only has to not run."""
    monkeypatch.setattr(pg_server_management, "psql_file",
                        lambda *args, **kwargs: (0, ""))


@pytest.fixture(autouse=True)
def default_spock_remote(monkeypatch, tmp_path):
    """Pin the Spock remote to the public default for these tests.

    They assert on pgEdge/spock URLs, which repo_for() derives from
    configuration/repository.json — a file a developer may have overridden to a
    private mirror (pgEdge/spock-priv). Point the loader at an absent path so it
    falls back to the built-in defaults, and the tests describe the URL *shape*
    regardless of whoever's override is on disk.
    """
    monkeypatch.setattr(repositories, "REPOSITORY_FILE",
                        tmp_path / "no-such-repository.json")


def a_node(name="n3", spock_major=""):
    node = Node(name=name, role="spock", host="local", address="localhost",
                pg_port=5434, restapi_port=8010, data_dir="/d",
                scope="pgedge-n3", config_file="/c", pgpass_file="/p",
                bin_dir="/usr/pgsql-17/bin")
    node.spock_major = spock_major
    return node


# ---------------------------------------------------------------------------
# which script
# ---------------------------------------------------------------------------


def test_bundled_script_is_chosen_by_major():
    assert sm.zodan_script("50").name == "zodan-511.sql"
    assert sm.zodan_script("60").name == "zodan-600.sql"


def test_unknown_major_is_rejected():
    with pytest.raises(ValueError, match="No zodan script"):
        sm.zodan_script("70")


def test_zodan_comes_from_the_source_checkout_when_it_is_on_that_ref(deployed_plan):
    deployed_plan.deploy_mode = "source"
    node = a_node(spock_major="60")
    executor = FakeExecutor({
        "rev-parse --verify -q HEAD": (True, "abc123"),
        "main^{commit}": (True, "abc123"),
    })

    remote, origin = sm.stage_zodan(executor, deployed_plan, node, "main")

    assert remote.endswith("zodan-main.sql")
    assert "checkout" in origin
    assert executor.ran("samples/Z0DAN/zodan.sql")


def test_zodan_is_fetched_from_the_branch_when_there_is_no_checkout(deployed_plan):
    node = a_node(spock_major="60")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "main")

    assert origin == ("https://raw.githubusercontent.com/pgEdge/spock/main/"
                      "samples/Z0DAN/zodan.sql")


def test_zodan_falls_back_to_the_bundled_copy_offline(deployed_plan):
    node = a_node(spock_major="60")
    # Truly offline: neither the raw fetch nor an authenticated clone reaches
    # GitHub, so the bundled copy is the last resort.
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, ""),
                             "curl": (False, ""),
                             "clone --depth 1": (False, "")})
    logger = RecordingLogger()

    remote, origin = sm.stage_zodan(executor, deployed_plan, node, "main",
                                    run_logger=logger)

    assert remote.endswith("zodan-600.sql")
    assert "bundled" in origin
    assert logger.said("falling back")


def test_a_spock60_node_loads_zodan_from_main(deployed_plan):
    """The mixed-version add depends on this: v5_STABLE's script forbids it."""
    deployed_plan.spock_major = "50"
    node = a_node(spock_major="60")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    sm.load_zodan(executor, deployed_plan, node)

    assert executor.ran("/pgEdge/spock/main/samples/Z0DAN/zodan.sql")


def test_a_spock50_node_loads_zodan_from_v5_stable(deployed_plan):
    deployed_plan.spock_major = "50"
    node = a_node(spock_major="50")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    sm.load_zodan(executor, deployed_plan, node)

    assert executor.ran("/pgEdge/spock/v5_STABLE/samples/Z0DAN/zodan.sql")


# ---------------------------------------------------------------------------
# a package install takes zodan from the release tag of its installed version,
# not the stale major branch (v5_STABLE still carries the 5.0.x script)
# ---------------------------------------------------------------------------


def test_tag_for_spock_version_takes_the_newest_matching_tag():
    tags = (
        "a\trefs/tags/v5.0.15\n"
        "b\trefs/tags/v5.1.0-beta.1\n"
        "c\trefs/tags/v5.1.0-beta.2\n"
        "d\trefs/tags/v5.2.0\n"
    )
    executor = FakeExecutor({"ls-remote --tags": (True, tags)})
    # Only pre-releases of 5.1.0 exist -> the latest pre-release wins.
    assert sm._tag_for_spock_version(executor, "5.1.0") == "v5.1.0-beta.2"


def test_tag_for_spock_version_prefers_the_final_release_over_pre_releases():
    tags = (
        "a\trefs/tags/v5.1.0-beta.1\n"
        "b\trefs/tags/v5.1.0\n"
    )
    executor = FakeExecutor({"ls-remote --tags": (True, tags)})
    assert sm._tag_for_spock_version(executor, "5.1.0") == "v5.1.0"


def test_tag_for_spock_version_is_empty_when_git_cannot_be_read():
    executor = FakeExecutor({"ls-remote --tags": (False, "")})
    assert sm._tag_for_spock_version(executor, "5.1.0") == ""


def test_a_package_node_loads_zodan_from_its_installed_release_tag(deployed_plan):
    # The reported bug: a 5.1.0 RPM got v5_STABLE's (5.0.x) zodan, which refuses
    # a 5.1.0 joiner that already carries lolor. It must resolve the 5.1.0 tag.
    deployed_plan.spock_major = "50"
    deployed_plan.deploy_mode = "packages"
    node = a_node(spock_major="50")
    executor = FakeExecutor({
        "extversion": (True, "5.1.0"),
        "ls-remote --tags": (True, "a\trefs/tags/v5.0.15\n"
                                    "b\trefs/tags/v5.1.0-beta.1\n"),
        "rev-parse": (False, ""),          # no source checkout on a package host
        "curl": (False, ""),               # private mirror 403s the raw fetch
    })

    sm.load_zodan(executor, deployed_plan, node)

    # The release tag was resolved and fetched through the host's git.
    assert executor.ran("clone --depth 1 --branch v5.1.0-beta.1")
    # ...and never fell through to the bundled 5.0.x script.
    assert not executor.ran("zodan-511.sql")


def test_a_source_build_keeps_its_exact_ref_and_does_not_resolve_a_tag(deployed_plan):
    deployed_plan.spock_major = "50"
    deployed_plan.deploy_mode = "source"
    node = a_node(spock_major="50")
    # A source build's checkout is authoritative; the ref it was built from is
    # passed in and must be used verbatim — no ls-remote tag resolution.
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    sm.load_zodan(executor, deployed_plan, node, branch="v5.0.5")

    assert not executor.ran("ls-remote --tags")
    assert executor.ran("v5.0.5/samples/Z0DAN/zodan.sql")


def test_a_stale_pin_for_another_major_is_ignored(deployed_plan):
    """Older versions of this tool auto-saved zodan_sql into cluster state."""
    deployed_plan.spock_major = "60"
    deployed_plan.zodan_sql = "zodan-511.sql"
    node = a_node(spock_major="60")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})
    logger = RecordingLogger()

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "main",
                               run_logger=logger)

    assert "raw.githubusercontent.com" in origin
    assert logger.said("ignoring the pinned zodan-511.sql")


def test_the_built_ref_outranks_the_bundled_default(deployed_plan):
    """configuration/config<major>.env pins a name for every install.

    It is a fallback, not a choice — a cluster built from tag v5.0.5 needs
    v5.0.5's zodan, whose floor is 5.0.4. The bundled copy tracks a later
    release that refuses to run against it.
    """
    deployed_plan.deploy_mode = "source"
    deployed_plan.zodan_sql = "zodan-511.sql"        # the config17.env pin
    node = a_node(spock_major="50")
    executor = FakeExecutor({"rev-parse": (False, "")})

    remote, origin = sm.stage_zodan(executor, deployed_plan, node, "v5.0.5")

    assert "pgEdge/spock/v5.0.5/samples/Z0DAN/zodan.sql" in origin
    assert remote.endswith("zodan-v5.0.5.sql")


def test_a_checkout_on_a_tag_is_recognised(deployed_plan):
    """Cloning a tag leaves a detached HEAD, so names cannot be compared."""
    deployed_plan.deploy_mode = "source"
    node = a_node(spock_major="50")
    executor = FakeExecutor({
        "rev-parse --verify -q HEAD": (True, "abc123"),
        "v5.0.5^{commit}": (True, "abc123"),
    })

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "v5.0.5")

    assert "the v5.0.5 checkout" in origin


def test_a_checkout_of_another_ref_is_not_used(deployed_plan):
    node = a_node(spock_major="50")
    executor = FakeExecutor({
        "rev-parse --verify -q HEAD": (True, "abc123"),
        "v5.0.5^{commit}": (True, "999999"),        # a different commit
    })

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "v5.0.5")

    assert "raw.githubusercontent.com" in origin


def test_a_custom_pin_is_still_an_instruction(deployed_plan, monkeypatch):
    """An air-gapped install names its own script and must keep getting it."""
    from pathlib import Path as _Path

    called = {}

    def remember(major, override=None):
        called["override"] = override
        return _Path("configuration/spock/zodan-511.sql")

    monkeypatch.setattr(sm, "zodan_script", remember)
    deployed_plan.zodan_sql = "my-own-zodan.sql"
    sm.stage_zodan(FakeExecutor(), deployed_plan, a_node(spock_major="50"),
                   "v5_STABLE")

    assert called["override"] == "my-own-zodan.sql"


def test_the_bundled_copy_is_still_the_last_resort(deployed_plan):
    """With no checkout and no network, the pinned default is what is left."""
    deployed_plan.spock_major = "50"
    deployed_plan.zodan_sql = "zodan-511.sql"
    node = a_node(spock_major="50")
    executor = FakeExecutor({"rev-parse": (False, ""), "curl": (False, ""),
                             "clone --depth 1": (False, "")})

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "v5_STABLE")

    assert "bundled zodan-511.sql" in origin


def test_a_pin_is_ignored_for_a_node_on_the_other_major(deployed_plan):
    deployed_plan.spock_major = "50"
    deployed_plan.zodan_sql = "zodan-511.sql"
    node = a_node(spock_major="60")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    _, origin = sm.stage_zodan(executor, deployed_plan, node, "main")

    assert "raw.githubusercontent.com" in origin


def test_staged_script_is_readable_by_the_database_user(deployed_plan):
    node = a_node(spock_major="60")
    executor = FakeExecutor({"rev-parse --abbrev-ref": (False, "")})

    remote, _ = sm.stage_zodan(executor, deployed_plan, node, "main")

    assert executor.ran(f"chown postgres: {remote}")
    assert executor.ran(f"chmod 644 {remote}")


# ---------------------------------------------------------------------------
# extensions and the join
# ---------------------------------------------------------------------------


def test_create_extensions_installs_spock_and_dblink(deployed_plan):
    executor = FakeExecutor()

    created = sm.create_extensions(executor, deployed_plan, a_node())

    assert created == list(sm.REQUIRED_EXTENSIONS)
    assert executor.ran("CREATE EXTENSION IF NOT EXISTS spock;")
    assert executor.ran("CREATE EXTENSION IF NOT EXISTS dblink;")


def test_add_node_calls_spock_add_node_on_the_new_node(deployed_plan):
    source, new = deployed_plan.node("n1"), deployed_plan.node("n2")
    executor = FakeExecutor({"CALL spock.add_node": (True, "Success rate: %100")})

    ok, output = sm.add_node(executor, deployed_plan, source, new)

    assert ok is True
    call = [c for c in executor.commands if "CALL spock.add_node" in c][-1]
    assert "'n1'" in call and "'n2'" in call
    assert f"port={new.pg_port}" in call


def test_a_failed_call_is_still_a_failure(deployed_plan):
    """A non-zero psql exit is unambiguous — no waiting will help."""
    source, new = deployed_plan.node("n1"), deployed_plan.node("n2")
    executor = FakeExecutor({"CALL spock.add_node": (False, "ERROR: boom")})

    ok, output = sm.add_node(executor, deployed_plan, source, new)

    assert ok is False
    assert "boom" in output


ZODAN_TAIL = """
NOTICE:  SUBSCRIPTION STATUS SUMMARY
NOTICE:  ==========================
NOTICE:  Total subscriptions: 2
NOTICE:  Replicating: 1
NOTICE:  With errors/issues: 0
NOTICE:  Success rate: %50.0
"""


def test_a_partial_rate_with_no_errors_is_not_a_verdict(deployed_plan):
    """zodan counts the instant it finishes: the reverse subscription it
    created seconds earlier is still initializing. Its own report says whether
    anything actually failed."""
    source, new = deployed_plan.node("n1"), deployed_plan.node("n2")
    executor = FakeExecutor({"CALL spock.add_node": (True, ZODAN_TAIL)})

    verdict, output = sm.add_node(executor, deployed_plan, source, new)

    assert verdict is None                      # "ask again", not "failed"
    assert sm.settled(output) is True


def test_a_reported_error_is_a_verdict(deployed_plan):
    source, new = deployed_plan.node("n1"), deployed_plan.node("n2")
    broken = ZODAN_TAIL.replace("With errors/issues: 0", "With errors/issues: 1")
    executor = FakeExecutor({"CALL spock.add_node": (True, broken)})

    verdict, output = sm.add_node(executor, deployed_plan, source, new)

    assert verdict is None
    assert sm.settled(output) is False


def test_nothing_replicating_is_not_settled():
    assert sm.settled(ZODAN_TAIL.replace("Replicating: 1", "Replicating: 0")) is False


def test_an_unreadable_report_is_not_settled():
    """Missing counters are "cannot tell", which is not "fine"."""
    assert sm.settled("zodan said something else entirely") is False
    assert sm.parse_subscription_summary("")["total"] is None


def test_waiting_ends_when_every_subscription_replicates(deployed_plan, monkeypatch):
    seen = {"polls": 0}

    def status(executor, plan, node):
        if node.name == "n2":
            return [{"name": "sub_n1_n2", "status": "replicating", "provider": "n1"}]
        seen["polls"] += 1
        return [{"name": "sub_n1_n2",
                 "status": "replicating" if seen["polls"] >= 3 else "initializing",
                 "provider": "n2"}]

    monkeypatch.setattr(sm, "subscription_status", status)

    ok, detail = sm.wait_for_subscriptions(
        lambda node: FakeExecutor(), deployed_plan,
        [deployed_plan.node("n1"), deployed_plan.node("n2")],
        timeout=10, interval=0.05,
    )

    assert ok is True
    assert "every subscription is replicating" in detail


def test_waiting_gives_up_and_names_what_is_stuck(deployed_plan, monkeypatch):
    monkeypatch.setattr(sm, "subscription_status", lambda e, p, node: [
        {"name": "sub_n1_n2", "status": "down", "provider": "n1"}])

    ok, detail = sm.wait_for_subscriptions(
        lambda node: FakeExecutor(), deployed_plan, [deployed_plan.node("n1")],
        timeout=0.2, interval=0.05,
    )

    assert ok is False
    assert "n1:sub_n1_n2=down" in detail


def test_parse_success_rate():
    assert sm.parse_success_rate("... Success rate: %100 ...") == 100
    assert sm.parse_success_rate("Success rate: 75") == 75
    assert sm.parse_success_rate("no verdict here") is None
    assert sm.parse_success_rate(None) is None


def test_enable_ddl_replication_sets_each_guc_separately(deployed_plan):
    """ALTER SYSTEM is rejected inside a multi-statement batch."""
    executor = FakeExecutor()

    sm.enable_ddl_replication(executor, deployed_plan, a_node())

    for guc in sm.DDL_REPLICATION_GUCS:
        assert executor.count(guc) >= 1


def test_sub_name_follows_zodans_convention():
    assert sm.sub_name("n1", "n3") == "sub_n1_n3"


# ---------------------------------------------------------------------------
# retargeting peers after a failover
# ---------------------------------------------------------------------------


@pytest.fixture
def retarget(monkeypatch, plan_factory):
    """Run retarget_after_failover against a recorded psql, not a server."""
    plan, _ = plan_factory(node_count=3)
    plan.db_password = "secret"
    calls = []
    replies = {}

    def fake_psql(executor, bin_dir, port, user, sql, **kwargs):
        calls.append(sql)
        for fragment, reply in replies.items():
            if fragment in sql:
                return reply
        return 0, ""

    monkeypatch.setattr(pg_server_management, "psql", fake_psql)

    def run(**reply_overrides):
        replies.update(reply_overrides)
        return spock_management_retarget(plan), calls

    def spock_management_retarget(plan):
        return sm.retarget_after_failover(
            lambda node: FakeExecutor({}), plan, plan.spock_nodes[0],
            "10.0.0.9", 5434,
        )

    return run


def test_every_peer_is_moved_onto_the_promoted_address(retarget):
    results, calls = retarget()

    assert all(entry["ok"] for entry in results)
    # Two peers, four steps each, and the new location in the interface.
    assert len(results) == 8
    assert any("10.0.0.9" in sql and "5434" in sql for sql in calls)


def test_the_subscription_is_restarted_rather_than_left_down(retarget):
    """Without the enable, the peer keeps reporting 'down' until its apply
    worker next cycles — which is what the operator is looking at."""
    _, calls = retarget()

    assert any("sub_enable" in sql for sql in calls)


def test_an_interface_that_already_exists_is_not_a_failure(retarget):
    """A cluster that has failed over to this address before already has the
    interface. The switch is what matters, and it needs exactly this one."""
    results, _ = retarget(
        node_add_interface=(1, 'ERROR:  interface n1_promoted_5434 for node '
                               'n1 already exists'))

    assert all(entry["ok"] for entry in results)


def test_spocks_own_wording_for_a_taken_name_is_tolerated_too(retarget):
    """What a second run of the failover suite met on a live cluster: Spock
    says 'already has interface named', not 'already exists', and the
    retarget scored a healthy repair as failed."""
    results, calls = retarget(
        node_add_interface=(1, 'ERROR:  node "n1" already has interface '
                               'named "n1_promoted_5434"'))

    assert all(entry["ok"] for entry in results)
    assert any("sub_alter_interface" in sql for sql in calls), "still switched"


def test_a_real_failure_is_still_reported(retarget):
    results, _ = retarget(
        sub_alter_interface=(1, "ERROR:  subscription not found"))

    failed = [entry for entry in results if not entry["ok"]]
    assert failed and all(e["step"] == "switch interface" for e in failed)
