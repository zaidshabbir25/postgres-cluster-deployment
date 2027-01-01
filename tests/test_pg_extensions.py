#!/usr/bin/env python3
"""Optional extensions: lolor and snowflake.

Two things here are worth more than the plumbing. The first is the package
name, which the two families spell differently and neither spelling is
derivable from the other. The second is the node identity GUC: both extensions
generate ids that embed a node number, nothing detects two nodes sharing one,
and the collision only ever surfaces as duplicate keys long afterwards.
"""

import re

import pytest

from aspects import pg_extensions
from aspects.cluster_model import ClusterPlan, Host, Node, ROLE_SPOCK, ROLE_STANDBY
from tests.conftest import FakeExecutor, RecordingLogger


PRELOADED = {"SHOW shared_preload_libraries": (True, "spock,lolor\n")}


class PatroniExecutor(FakeExecutor):
    """A node whose server reports a GUC once Patroni has applied it.

    `lag` is how many times SHOW still gives the old answer after edit-config,
    standing in for the wait until Patroni's next HA loop.
    """

    def __init__(self, replies=None, lag=0):
        super().__init__(replies=replies)
        self.dcs = {}
        self.lag = lag

    def _answer(self, command):
        written = re.search(r"postgresql\.parameters\.([\w.]+)=(\S+)", command)
        if written:
            self.dcs[written.group(1)] = written.group(2)
        shown = re.search(r"SHOW (\w+\.node)", command)
        if shown and shown.group(1) in self.dcs:
            self.commands.append(command)
            if self.lag:
                self.lag -= 1
                return True, ""
            return True, self.dcs[shown.group(1)] + "\n"
        return super()._answer(command)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """A simulated clock: waiting for Patroni must not cost real seconds."""
    now = [0.0]
    monkeypatch.setattr(pg_extensions.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(pg_extensions.time, "sleep",
                        lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


def loaded(**extra):
    """An executor on a node where the preloaded libraries are what a cluster
    deployed with --pg-extensions would have."""
    replies = dict(PRELOADED)
    replies.update(extra)
    return PatroniExecutor(replies=replies)


def node(name, role=ROLE_SPOCK, leader=None):
    return Node(name=name, role=role, host="h0", address="10.0.1.10",
                pg_port=5432, restapi_port=8008, data_dir=f"/var/lib/pgedge/{name}",
                scope=f"pgedge-{name}", config_file=f"/etc/patroni/{name}.yml",
                pgpass_file="/p", bin_dir="/usr/pgsql-17/bin", leader=leader)


def plan_with(names=("n1", "n2"), standbys=(), **kwargs):
    host = Host(name="h0", address="10.0.1.10")
    host.family = kwargs.pop("family", "rhel")
    host.bin_dir = "/usr/pgsql-17/bin"
    plan = ClusterPlan(cluster_name="pgedge", pg_major="17", pg_version="17.11",
                       hosts=[host], **kwargs)
    plan.nodes = [node(name) for name in names]
    plan.nodes += [node(name, ROLE_STANDBY, leader=leader)
                   for name, leader in standbys]
    return plan


# ---------------------------------------------------------------------------
# reading --pg-extensions
# ---------------------------------------------------------------------------


def test_the_default_is_none_and_costs_nothing():
    assert pg_extensions.parse("none") == []
    assert pg_extensions.parse("") == []
    assert pg_extensions.parse(None) == []


def test_both_extensions_can_be_named_with_or_without_the_package_prefix():
    one = pg_extensions.parse("pgedge-lolor,pgedge-snowflake")
    two = pg_extensions.parse("lolor, snowflake")

    assert [item["name"] for item in one] == ["lolor", "snowflake"]
    assert one == two


def test_the_mode_follows_the_cluster_unless_an_entry_overrides_it():
    """A source-built cluster has no pgEdge repository to install from."""
    assert pg_extensions.parse("pgedge-lolor", default_mode="source") == [
        {"name": "lolor", "mode": "source", "ref": "main"}
    ]
    assert pg_extensions.parse("pgedge-lolor:packages", default_mode="source") == [
        {"name": "lolor", "mode": "packages", "ref": ""}
    ]


def test_a_source_entry_can_name_the_branch_or_tag_to_build():
    assert pg_extensions.parse("pgedge-lolor:source@v1.2.0") == [
        {"name": "lolor", "mode": "source", "ref": "v1.2.0"}
    ]


def test_a_ref_on_a_packaged_entry_is_refused_rather_than_ignored():
    """A package comes at whatever version the channel carries, so a ref there
    would silently mean nothing."""
    with pytest.raises(ValueError, match="only applies to a source build"):
        pg_extensions.parse("pgedge-lolor:packages@v1.2.0")


def test_an_unknown_extension_names_the_ones_that_exist():
    with pytest.raises(ValueError, match="pgedge-lolor, pgedge-snowflake"):
        pg_extensions.parse("pgedge-timescale")


def test_naming_the_same_extension_twice_is_refused():
    with pytest.raises(ValueError, match="listed twice"):
        pg_extensions.parse("pgedge-lolor:source,lolor:packages")


def test_the_selection_round_trips_through_the_flag_value():
    text = "pgedge-lolor:source@v1.2.0,pgedge-snowflake:packages"

    assert pg_extensions.unparse(pg_extensions.parse(text)) == text
    assert pg_extensions.unparse([]) == "none"


# ---------------------------------------------------------------------------
# package names
# ---------------------------------------------------------------------------


def test_each_family_spells_the_package_its_own_way():
    lolor = pg_extensions.CATALOG["lolor"]
    snowflake = pg_extensions.CATALOG["snowflake"]

    assert lolor.package("rhel", "18") == "pgedge-lolor_18"
    assert lolor.package("deb", "17") == "pgedge-postgresql-17-lolor"
    assert snowflake.package("rhel", "17") == "pgedge-snowflake_17"
    assert snowflake.package("deb", "17") == "pgedge-postgresql-17-snowflake"


def test_only_the_packaged_entries_become_packages():
    selections = pg_extensions.parse("pgedge-lolor:packages,pgedge-snowflake:source")

    assert pg_extensions.packages_for(selections, "rhel", "17") == \
        ["pgedge-lolor_17"]


def test_installing_nothing_runs_no_package_manager():
    executor = FakeExecutor()

    assert pg_extensions.install_packages(executor, "rhel", [], "17") == []
    assert executor.commands == []


# ---------------------------------------------------------------------------
# what cannot work
# ---------------------------------------------------------------------------


def test_lolor_needs_postgres_16():
    selections = pg_extensions.parse("pgedge-lolor")

    with pytest.raises(ValueError, match="needs PostgreSQL 16"):
        pg_extensions.validate(selections, "15")
    assert pg_extensions.validate(selections, "16") is True
    assert pg_extensions.validate(selections, "17.11") is True


def test_a_beta_major_is_read_as_its_number():
    assert pg_extensions.validate(pg_extensions.parse("pgedge-lolor"),
                                  "19beta3") is True


def test_snowflake_cannot_identify_more_nodes_than_its_guc_allows():
    selections = pg_extensions.parse("pgedge-snowflake")

    with pytest.raises(ValueError, match="1..1023"):
        pg_extensions.validate(selections, "17", node_count=1024)


# ---------------------------------------------------------------------------
# node identity
# ---------------------------------------------------------------------------


def test_the_node_number_comes_from_the_node_name():
    plan = plan_with(("n1", "n2", "n3"))

    assert [pg_extensions.node_id(plan, n) for n in plan.spock_nodes] == [1, 2, 3]


def test_a_node_added_after_a_removal_does_not_reuse_a_live_number():
    """Position would: remove n2 and n3 slides to second, so the next node
    added is handed 3 — which n3 is already generating ids under."""
    plan = plan_with(("n1", "n3"))

    assert pg_extensions.node_id(plan, plan.node("n3")) == 3
    assert pg_extensions.node_id(plan, node("n4")) == 4


def test_a_standby_keeps_its_leaders_number():
    """It is a byte-for-byte copy, and a promotion must not change the number
    the ids issued before it were generated under."""
    plan = plan_with(("n1", "n2"), standbys=[("n1s1", "n1")])

    assert pg_extensions.node_id(plan, plan.node("n1s1")) == \
        pg_extensions.node_id(plan, plan.node("n1"))


def test_names_without_numbers_fall_back_to_position():
    plan = plan_with(("alpha", "beta"))

    assert [pg_extensions.node_id(plan, n) for n in plan.spock_nodes] == [1, 2]


def test_names_that_collide_on_their_number_fall_back_to_position():
    plan = plan_with(("a1", "b1"))

    assert sorted(pg_extensions.node_id(plan, n) for n in plan.spock_nodes) == [1, 2]


# ---------------------------------------------------------------------------
# building from source
# ---------------------------------------------------------------------------


def test_a_source_build_clones_the_ref_and_builds_with_pgxs():
    """Both repositories document exactly this: pg_config on PATH, then
    make USE_PGXS=1 and make USE_PGXS=1 install."""
    executor = FakeExecutor(replies={"pg_config --sharedir": (True, "/usr/share/pg")})
    spec = pg_extensions.CATALOG["lolor"]

    details = pg_extensions.build(executor, spec, "v1.2.0", "/usr/pgsql-17/bin")

    assert executor.ran("git clone --branch v1.2.0 --depth 1 "
                        "https://github.com/pgEdge/lolor.git")
    assert any("USE_PGXS=1 make" in c and "PATH=/usr/pgsql-17/bin:$PATH" in c
               for c in executor.commands)
    assert any("USE_PGXS=1 make install" in c for c in executor.commands)
    assert details["ref"] == "v1.2.0"


def test_a_build_that_installed_no_control_file_is_a_failure():
    """CREATE EXTENSION would fail much later, with nothing pointing here."""
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/usr/share/pg"),
        "test -f /usr/share/pg/extension/lolor.control": (False, ""),
    })

    with pytest.raises(RuntimeError, match="nothing for CREATE EXTENSION"):
        pg_extensions.build(executor, pg_extensions.CATALOG["lolor"], "main",
                            "/usr/pgsql-17/bin")


def test_building_on_a_packaged_cluster_installs_the_headers_first():
    """pg_config and the server headers come from the -devel package; a
    source-built cluster already has both."""
    plan = plan_with(deploy_mode="packages")
    executor = FakeExecutor(replies={"pg_config --sharedir": (True, "/usr/share/pg")})
    selections = pg_extensions.parse("pgedge-lolor:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections)

    assert any("pgedge-postgresql17-devel" in c for c in executor.commands)


def test_building_on_a_source_cluster_does_not_reinstall_the_toolchain():
    plan = plan_with(deploy_mode="source")
    executor = FakeExecutor(replies={"pg_config --sharedir": (True, "/usr/share/pg")})
    selections = pg_extensions.parse("pgedge-lolor:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections)

    assert not any("devel" in c for c in executor.commands)


def test_build_on_host_targets_an_overridden_prefix_for_a_different_major():
    """A node added on a different PostgreSQL major builds its extensions into
    its own prefix, not the cluster's. Otherwise its database has none of them
    and the joining structure sync's CREATE EXTENSION postgis fails."""
    plan = plan_with(deploy_mode="source")            # cluster host is pg17
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/opt/pgedge/pg18/share"),
    })
    selections = pg_extensions.parse("pgedge-lolor:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections,
                                bin_dir="/opt/pgedge/pg18/bin", pg_major="18")

    built = "\n".join(executor.commands)
    assert "/opt/pgedge/pg18/bin" in built            # compiled against pg18
    assert "/usr/pgsql-17/bin" not in built           # not the cluster's pg17


def test_build_on_host_installs_devel_headers_for_the_overridden_major():
    """On a packaged cluster the override also picks the new node's -devel
    headers, not the cluster major's."""
    plan = plan_with(deploy_mode="packages")          # cluster is pg17
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/opt/pgedge/pg18/share")})
    selections = pg_extensions.parse("pgedge-lolor:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections,
                                bin_dir="/opt/pgedge/pg18/bin", pg_major="18")

    assert any("pgedge-postgresql18-devel" in c for c in executor.commands)
    assert not any("pgedge-postgresql17-devel" in c for c in executor.commands)


def test_build_on_host_defaults_to_the_hosts_prefix():
    """With no override, it still builds against the host's own bin_dir — the
    cluster-major path every ordinary deploy relies on."""
    plan = plan_with(deploy_mode="source")
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/usr/share/pg")})
    selections = pg_extensions.parse("pgedge-lolor:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections)

    assert any("/usr/pgsql-17/bin" in c for c in executor.commands)


def test_nothing_is_built_when_every_entry_is_a_package():
    plan = plan_with()
    executor = FakeExecutor()

    assert pg_extensions.build_on_host(
        executor, plan, plan.hosts[0], pg_extensions.parse("pgedge-lolor")
    ) == {}
    assert executor.commands == []


# ---------------------------------------------------------------------------
# creating them in the database
# ---------------------------------------------------------------------------


def test_the_guc_is_set_in_the_same_session_as_the_load_that_defines_it():
    """snowflake.node does not exist until snowflake's library has run its
    _PG_init, and ALTER SYSTEM validates against the GUCs the current session
    knows. Setting it on its own fails with "unrecognized configuration
    parameter" — which is exactly what a real deployment hit."""
    plan = plan_with(("n1", "n2"), ha="none",
                     pg_extensions=pg_extensions.parse("pgedge-snowflake"))
    executor = FakeExecutor()

    created = pg_extensions.create_on_node(executor, plan, plan.node("n2"))

    assert created == ["snowflake"]
    setting = next(c for c in executor.commands
                   if "ALTER SYSTEM SET snowflake.node" in c)
    assert "LOAD" in setting and "snowflake" in setting, \
        "the LOAD has to share the session with the ALTER SYSTEM"
    assert setting.index("LOAD") < setting.index("ALTER SYSTEM")


def test_the_extension_is_created_before_its_guc_is_set():
    """CREATE EXTENSION does not load the library, but it does put it in place
    for the LOAD that follows."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded()

    pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    extension = next(i for i, c in enumerate(executor.commands)
                     if "CREATE EXTENSION IF NOT EXISTS lolor" in c)
    guc = next(i for i, c in enumerate(executor.commands)
               if "edit-config" in c and "lolor.node" in c)
    assert extension < guc


def test_lolor_allows_other_sessions_in_the_create_statement():
    """lolor refuses CREATE EXTENSION while other sessions are connected
    (Patroni keeps some open on the leader); the setting that lifts that is
    SET in the same statement, before CREATE, so it is the same session."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded()

    pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    create = next(c for c in executor.commands
                  if "CREATE EXTENSION IF NOT EXISTS lolor" in c)
    assert "SET lolor.allow_other_sessions = on" in create
    assert create.index("allow_other_sessions") < create.index("CREATE EXTENSION")


def test_snowflake_create_has_no_allow_other_sessions_prelude():
    """Only lolor needs it; a plain extension's CREATE is unchanged."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-snowflake"))
    executor = loaded()

    pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    create = next(c for c in executor.commands
                  if "CREATE EXTENSION IF NOT EXISTS snowflake" in c)
    assert "allow_other_sessions" not in create


def test_a_refused_load_falls_back_to_setting_the_guc_alone(logger):
    """A packaged build may name its library something else; the GUC can still
    be recognised if that library happens to be preloaded."""
    plan = plan_with(ha="none", pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded(**{"LOAD": (False, "could not access file")})

    created = pg_extensions.create_on_node(executor, plan, plan.node("n1"),
                                           run_logger=logger)

    assert created == ["lolor"]
    assert any("ALTER SYSTEM SET lolor.node" in c and "LOAD" not in c
               for c in executor.commands)
    assert logger.said("trying without it")


def test_each_node_is_given_its_own_number():
    plan = plan_with(("n1", "n2", "n3"),
                     pg_extensions=pg_extensions.parse("pgedge-lolor"))
    seen = []
    for target in plan.spock_nodes:
        executor = loaded()
        pg_extensions.create_on_node(executor, plan, target)
        seen.append(next(c for c in executor.commands
                         if "edit-config" in c and "lolor.node" in c))
        assert "CREATE EXTENSION IF NOT EXISTS lolor" in " ".join(executor.commands)

    assert "lolor.node=1" in seen[0]
    assert "lolor.node=2" in seen[1]
    assert "lolor.node=3" in seen[2]


def test_the_id_reaches_the_standbys_through_the_scope():
    """ALTER SYSTEM writes postgresql.auto.conf, which is not replicated: a
    standby promoted without the id fails every snowflake.nextval()."""
    plan = plan_with(standbys=(("n1s1", "n1"),),
                     pg_extensions=pg_extensions.parse("pgedge-snowflake"))
    executor = loaded()

    pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    edit = next(c for c in executor.commands if "edit-config" in c)
    assert "pgedge-n1 " in edit
    assert "postgresql.parameters.snowflake.node=1" in edit
    assert not executor.ran("ALTER SYSTEM"), \
        "postgresql.auto.conf would shadow the DCS value from then on"


def test_the_id_is_waited_for_until_the_server_reports_it(clock):
    """Patroni applies it on its next HA loop; an id still in flight would
    pass the cluster-wide uniqueness check as an empty value."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-snowflake"))
    executor = loaded()
    executor.lag = 4

    pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    assert sum("SHOW snowflake.node" in c for c in executor.commands) == 5
    assert clock[0] == 4 * pg_extensions.IDENTITY_INTERVAL


def test_an_id_the_server_never_reports_is_an_error():
    """An older value in postgresql.auto.conf outranks the DCS."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor(replies={**PRELOADED,
                                     "SHOW lolor.node": (True, "7\n")})

    with pytest.raises(RuntimeError, match="still reports '7'.*auto.conf"):
        pg_extensions.create_on_node(executor, plan, plan.node("n1"))


def test_a_refused_dcs_write_is_an_error():
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded(**{"edit-config": (False, "no such scope")})

    with pytest.raises(RuntimeError, match="lolor.node = 1.*no such scope"):
        pg_extensions.create_on_node(executor, plan, plan.node("n1"))


def test_a_cluster_with_no_extensions_creates_nothing():
    plan = plan_with()
    executor = FakeExecutor()

    assert pg_extensions.create_on_node(executor, plan, plan.node("n1")) == []
    assert executor.commands == []


def test_the_plan_summary_says_which_extensions_were_asked_for():
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor:source@v1.2.0"))
    plain = plan_with()

    assert any("pgedge-lolor:source@v1.2.0" in line
               for line in plan.summary_lines())
    assert any("Extensions     : none" in line for line in plain.summary_lines())


# ---------------------------------------------------------------------------
# lolor's own tables
# ---------------------------------------------------------------------------


def test_lolors_tables_are_added_to_a_replication_set():
    """Without this lolor is installed and inert: large objects land in
    lolor.pg_largeobject and replicate nowhere."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor()

    added, problems = pg_extensions.replicate_tables(executor, plan,
                                                     plan.node("n1"))

    assert added == ["lolor.pg_largeobject", "lolor.pg_largeobject_metadata",
                     "lolor.pg_largeobject_description"]
    assert problems == []


def test_a_table_already_in_the_set_is_not_a_problem():
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor(replies={
        "repset_add_table": (False, "ERROR: table is already in the set"),
    })

    added, problems = pg_extensions.replicate_tables(executor, plan,
                                                     plan.node("n1"))

    assert len(added) == 3 and problems == []


def test_a_table_an_older_lolor_does_not_have_is_skipped():
    """pg_largeobject_description arrived in lolor 2.0.0."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor(replies={"to_regclass": (True, "f\n")})

    added, problems = pg_extensions.replicate_tables(executor, plan,
                                                     plan.node("n1"))

    assert added == ["lolor.pg_largeobject", "lolor.pg_largeobject_metadata"]
    assert problems == []
    assert not any("repset_add_table" in c and "description" in c
                   for c in executor.commands)


def test_snowflake_has_no_tables_of_its_own_to_replicate():
    """Its sequences live in the user's own tables, which Spock already
    carries."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-snowflake"))
    executor = FakeExecutor()

    assert pg_extensions.replicate_tables(executor, plan, plan.node("n1")) == ([], [])
    assert executor.commands == []


def test_a_bad_value_is_a_usage_error_not_a_traceback():
    """It is caught before anything is touched, so the message has to say what
    is wrong rather than where it broke."""
    import argparse
    from deployment import cli

    args = argparse.Namespace(pg_extensions="pgedge-timescale", mode="packages",
                              pg_version="", pg_major="17", nodes=2)

    with pytest.raises(SystemExit) as raised:
        cli._extensions(args)
    assert raised.value.code == cli.EXIT_USAGE


# ---------------------------------------------------------------------------
# ACE — a tool beside the cluster, not an extension inside it
# ---------------------------------------------------------------------------


def test_ace_has_one_package_name_for_every_server_and_both_families():
    """It talks to the cluster from outside, so nothing about it is tied to a
    PostgreSQL major — unlike the extensions, which are built into one."""
    ace = pg_extensions.CATALOG["ace"]

    assert ace.package("rhel", "17") == "pgedge-ace"
    assert ace.package("deb", "17") == "pgedge-ace"
    assert ace.package("rhel", "18") == "pgedge-ace"
    assert ace.is_tool


def test_ace_is_selected_like_the_others():
    assert pg_extensions.parse("pgedge-ace") == [
        {"name": "ace", "mode": "packages", "ref": ""}
    ]
    assert pg_extensions.parse("ace:source@v1.0.0") == [
        {"name": "ace", "mode": "source", "ref": "v1.0.0"}
    ]


def test_ace_has_no_postgres_version_floor():
    assert pg_extensions.validate(pg_extensions.parse("pgedge-ace"), "15") is True


def test_building_ace_uses_go_and_installs_the_binary_on_path():
    """ACE's README: install Go, `go build -o ace ./cmd/ace/`, then put the
    binary somewhere on PATH."""
    executor = FakeExecutor(replies={"go version": (True, "go version go1.26.1 linux/amd64")})

    details = pg_extensions.build(executor, pg_extensions.CATALOG["ace"],
                                  "v1.0.0", "/usr/pgsql-17/bin")

    assert executor.ran("git clone --branch v1.0.0 --depth 1 "
                        "https://github.com/pgEdge/ace.git")
    assert any("go build -o ace ./cmd/ace/" in c for c in executor.commands)
    assert executor.ran("install -m 0755 /opt/pgedge/build/ace/ace "
                        "/usr/local/bin/ace")
    assert details["binary"] == "/usr/local/bin/ace"
    # Nothing about PostgreSQL: no PGXS, no pg_config, no control file.
    assert not any("USE_PGXS" in c or "pg_config" in c for c in executor.commands)


# ---------------------------------------------------------------------------
# postgis: upstream, autotools, pinned to the 3.6 series
# ---------------------------------------------------------------------------

LS_REMOTE_POSTGIS = (
    "a1\trefs/tags/3.5.3\n"
    "b2\trefs/tags/3.6.0\n"
    "c3\trefs/tags/3.6.1\n"
    "d4\trefs/tags/3.6.2rc1\n"     # a pre-release of a newer patch — must lose
    "e5\trefs/tags/3.7.0\n"
)


def test_postgis_is_named_plainly_not_pgedge_prefixed():
    assert "postgis" in pg_extensions.known_names()
    assert "pgedge-postgis" not in pg_extensions.known_names()
    # but either spelling still parses
    assert pg_extensions.parse("postgis")[0]["name"] == "postgis"
    assert pg_extensions.parse("pgedge-postgis")[0]["name"] == "postgis"


def test_postgis_package_names_per_family():
    spec = pg_extensions.CATALOG["postgis"]
    assert spec.package("rhel", "17") == "postgis36_17"
    assert spec.package("deb", "17") == "postgresql-17-postgis-3"


def test_postgis_source_entry_carries_no_fixed_ref():
    """It is pinned to a series, not a branch: the tag is resolved at build."""
    assert pg_extensions.parse("postgis:source") == [
        {"name": "postgis", "mode": "source", "ref": ""}
    ]


def test_postgis_resolves_the_newest_stable_3_6_tag():
    executor = FakeExecutor(replies={"git ls-remote": (True, LS_REMOTE_POSTGIS)})
    spec = pg_extensions.CATALOG["postgis"]

    ref = pg_extensions.resolve_source_ref(executor, spec, "")

    assert ref == "3.6.1"      # not 3.5.3, not 3.7.0, not the 3.6.2 rc


def test_postgis_honours_an_explicit_in_series_ref_but_refuses_an_outside_one():
    executor = FakeExecutor(replies={"git ls-remote": (True, LS_REMOTE_POSTGIS)})
    spec = pg_extensions.CATALOG["postgis"]

    assert pg_extensions.resolve_source_ref(executor, spec, "3.6.0") == "3.6.0"
    with pytest.raises(ValueError, match="3.6.x series"):
        pg_extensions.resolve_source_ref(executor, spec, "3.7.0")


def test_postgis_source_build_uses_autotools_and_the_geo_deps():
    plan = plan_with(deploy_mode="source")
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/usr/share/pg"),
        "git ls-remote": (True, LS_REMOTE_POSTGIS),
    })
    selections = pg_extensions.parse("postgis:source")

    pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections)

    # autotools, not PGXS
    assert any("./autogen.sh" in c for c in executor.commands)
    assert any("./configure" in c and "--with-pgconfig=" in c
               for c in executor.commands)
    assert not any("USE_PGXS" in c for c in executor.commands)
    # GEOS/PROJ/GDAL dev packages were installed (rhel host)
    assert any("geos-devel" in c for c in executor.commands)
    assert any("gdal-devel" in c for c in executor.commands)
    assert any("proj-devel" in c for c in executor.commands)
    # the resolved 3.6.x tag is what got cloned
    assert executor.ran("git clone --branch 3.6.1 --depth 1 "
                        "https://github.com/postgis/postgis.git")


def test_postgis_missing_geo_dep_fails_loudly_with_an_epel_hint():
    """A missing GEOS/PROJ/GDAL -devel should stop here, naming the package and
    pointing at EPEL/CRB — not surface 20 minutes later from ./configure."""
    plan = plan_with(deploy_mode="source")
    executor = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/usr/share/pg"),
        "git ls-remote": (True, LS_REMOTE_POSTGIS),
        "install -y geos-devel": (False, "No match for argument: geos-devel"),
    })
    selections = pg_extensions.parse("postgis:source")

    with pytest.raises(RuntimeError, match="epel-release"):
        pg_extensions.build_on_host(executor, plan, plan.hosts[0], selections)

    # it failed before cloning/building postgis
    assert not any("git clone --branch 3.6" in c for c in executor.commands)


def test_a_failed_optional_extension_is_skipped_and_the_deploy_continues():
    """A build/install failure in one add-on drops just that add-on from the
    plan; the others stay and the deployment is free to carry on to
    cross-wiring."""
    from deployment import deploy_cluster
    from tests.conftest import RecordingLogger

    plan = plan_with(deploy_mode="source")
    plan.pg_extensions = pg_extensions.parse("pgedge-lolor:source,postgis:source")

    # lolor builds fine; postgis fails because a geo -devel package will not
    # install (the pgEdge repo stream error in the real log, here a bad dep).
    fake = FakeExecutor(replies={
        "pg_config --sharedir": (True, "/usr/share/pg"),
        "git ls-remote": (True, LS_REMOTE_POSTGIS),
        "install -y geos-devel": (False, "No match for argument: geos-devel"),
    })
    deployer = deploy_cluster.ClusterDeployer(plan, run_logger=RecordingLogger())
    deployer.executors["h0"] = fake      # skip connect()

    summary = deployer.step_pg_extensions()      # must NOT raise

    # postgis dropped, lolor kept — downstream create/replicate will skip it
    assert [item["name"] for item in plan.pg_extensions] == ["lolor"]
    assert "postgis" in deployer.results["pg_extensions_skipped"]
    assert any("postgis" in w and "skipped" in w for w in deployer.warnings)
    assert "lolor" in summary and "skipped" in summary and "postgis" in summary


def test_postgis_needs_no_node_identity_and_no_preload():
    spec = pg_extensions.CATALOG["postgis"]
    assert spec.guc == ""
    assert spec.preload is False
    assert pg_extensions.preload_libraries(
        pg_extensions.parse("postgis")) == []


def test_a_host_with_a_new_enough_go_keeps_it():
    executor = FakeExecutor(replies={"go version": (True, "go version go1.27.0 linux/amd64")})

    assert pg_extensions.ensure_go(executor) == "1.27.0"
    assert not any("go.dev/dl" in c for c in executor.commands)


def test_a_host_with_no_go_gets_the_official_release():
    """No distribution ships Go 1.26 yet, so the release tarball is the only
    way to get one."""
    executor = FakeExecutor(replies={"go version": (False, "")})

    pg_extensions.ensure_go(executor, arch="aarch64")

    assert any("go.dev/dl/go" in c and "linux-arm64.tar.gz" in c
               for c in executor.commands)
    assert executor.ran("tar -C /usr/local -xzf")


def test_a_host_with_an_old_go_is_upgraded():
    executor = FakeExecutor(replies={"go version": (True, "go version go1.21.5 linux/amd64")})

    pg_extensions.ensure_go(executor)

    assert any("go.dev/dl/go" in c for c in executor.commands)


def test_a_built_ace_that_cannot_run_is_a_failure():
    executor = FakeExecutor(replies={
        "go version": (True, "go version go1.26.1 linux/amd64"),
        "/usr/local/bin/ace --version": (False, "cannot execute"),
    })

    with pytest.raises(RuntimeError, match="does not run"):
        pg_extensions.build(executor, pg_extensions.CATALOG["ace"], "main",
                            "/usr/pgsql-17/bin")


def test_ace_is_never_created_in_a_database():
    """There is no CREATE EXTENSION ace, and no node identity to give it."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-ace"))
    executor = FakeExecutor()

    assert pg_extensions.create_on_node(executor, plan, plan.node("n1")) == []
    assert pg_extensions.installed_versions(executor, plan, plan.node("n1")) == {}
    assert pg_extensions.node_identities(executor, plan, plan.node("n1")) == {}
    assert executor.commands == []


def test_a_mixed_selection_creates_only_the_in_database_half():
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-ace,pgedge-snowflake"))
    executor = PatroniExecutor()

    assert pg_extensions.create_on_node(executor, plan, plan.node("n1")) == \
        ["snowflake"]


def test_an_installed_tool_is_reported_by_asking_the_binary():
    """A tool leaves no row in pg_extension; the binary answering is the only
    evidence it is there."""
    executor = FakeExecutor(replies={"ace --version": (True, "ace 1.0.0\n")})

    versions = pg_extensions.tool_versions(
        executor, selections=pg_extensions.parse("pgedge-ace")
    )

    assert versions == {"ace": "ace 1.0.0"}


def test_building_ace_alone_does_not_install_postgres_headers():
    """It compiles against nothing of PostgreSQL's."""
    plan = plan_with(deploy_mode="packages")
    executor = FakeExecutor(replies={"go version": (True, "go version go1.26.1 linux/amd64")})

    pg_extensions.build_on_host(executor, plan, plan.hosts[0],
                                pg_extensions.parse("pgedge-ace:source"))

    assert not any("devel" in c for c in executor.commands)


def test_a_mixed_build_still_installs_the_postgres_toolchain():
    plan = plan_with(deploy_mode="packages")
    executor = FakeExecutor(replies={
        "go version": (True, "go version go1.26.1 linux/amd64"),
        "pg_config --sharedir": (True, "/usr/share/pg"),
    })

    pg_extensions.build_on_host(
        executor, plan, plan.hosts[0],
        pg_extensions.parse("pgedge-ace:source,pgedge-lolor:source"),
    )

    assert any("pgedge-postgresql17-devel" in c for c in executor.commands)
    assert any("go build" in c for c in executor.commands)


# ---------------------------------------------------------------------------
# when they are created
# ---------------------------------------------------------------------------


def test_extensions_are_created_after_the_cross_wire_not_before():
    """zodan's add_node verifies the joining node's database is clean: it
    refuses one carrying the lolor schema, or in fact any user table. Creating
    these before cross-wiring makes the cluster impossible to wire together,
    which is what a real deployment hit. This reads the registration order
    because that order is the whole fix."""
    from pathlib import Path

    source = Path("deployment/deploy_cluster.py").read_text()
    crosswire = source.index('self.step_crosswire)')
    creating = source.index('self.step_create_pg_extensions)')
    repsets = source.index('self.step_replicate_extension_tables,')

    assert crosswire < creating, \
        "CREATE EXTENSION must come after spock.add_node has joined the nodes"
    assert creating < repsets, \
        "the tables cannot join a repset before the extension creates them"


def test_an_extension_already_present_is_left_alone():
    """A node joining an existing cluster receives the extension's tables
    through zodan's structure sync before this runs."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded(**{"FROM pg_extension WHERE extname": (True, "1\n")})

    created = pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    assert created == ["lolor"]
    assert not any("CREATE EXTENSION" in c for c in executor.commands)
    # The identity still gets set: that is the part nobody can reconstruct by
    # hand without knowing what every other node holds.
    assert any("edit-config" in c and "lolor.node=" in c for c in executor.commands)


def test_a_joining_node_still_gets_its_identity_when_creation_collides(logger):
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded(**{
        "FROM pg_extension WHERE extname": (True, ""),
        "CREATE EXTENSION": (False, 'ERROR:  relation "pg_largeobject" already exists'),
    })

    created = pg_extensions.create_on_node(executor, plan, plan.node("n1"),
                                           run_logger=logger, strict=False)

    assert created == ["lolor"]
    assert logger.said("could not create lolor")
    assert any("edit-config" in c and "lolor.node=" in c for c in executor.commands)


def test_a_fresh_deployment_still_fails_loudly_on_a_bad_create():
    """Strict is the default: on a fresh cluster there is no replicated
    structure to collide with, so a failure there is a real one."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = loaded(**{
        "FROM pg_extension WHERE extname": (True, ""),
        "CREATE EXTENSION": (False, "ERROR:  could not open extension control file"),
    })

    with pytest.raises(Exception):
        pg_extensions.create_on_node(executor, plan, plan.node("n1"))


# ---------------------------------------------------------------------------
# shared_preload_libraries
# ---------------------------------------------------------------------------


def test_lolor_must_be_preloaded_and_snowflake_need_not_be():
    """lolor refuses to be loaded on demand: the hook that protects large
    objects when the extension is dropped is only in every backend when the
    library is preloaded."""
    assert pg_extensions.CATALOG["lolor"].preload is True
    assert pg_extensions.CATALOG["snowflake"].preload is False
    assert pg_extensions.CATALOG["ace"].preload is False


def test_the_preload_list_covers_only_what_needs_it():
    selections = pg_extensions.parse("pgedge-lolor,pgedge-snowflake,pgedge-ace")

    assert pg_extensions.preload_libraries(selections) == ["lolor"]
    assert pg_extensions.preload_libraries([]) == []


def test_a_cluster_asking_for_lolor_preloads_it_from_the_start():
    """shared_preload_libraries is read at startup, so adding it afterwards
    costs a restart — and the deployment creates the extension in the same
    run that bootstraps the server."""
    from aspects import patroni_management

    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    config = patroni_management.build_config(plan, plan.node("n1"))
    libraries = config["bootstrap"]["dcs"]["postgresql"]["parameters"][
        "shared_preload_libraries"]

    assert "spock" in libraries and "lolor" in libraries


def test_spock_is_still_preloaded_when_nothing_else_is_asked_for():
    from aspects import patroni_management

    plan = plan_with()
    config = patroni_management.build_config(plan, plan.node("n1"))

    assert config["bootstrap"]["dcs"]["postgresql"]["parameters"][
        "shared_preload_libraries"] == "spock"


def test_creating_lolor_without_the_preload_says_how_to_fix_it():
    """Otherwise this surfaces as psql's own message, which names the problem
    but not where this cluster configures it."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor(replies={
        "SHOW shared_preload_libraries": (True, "spock\n"),
    })

    with pytest.raises(RuntimeError, match="not in shared_preload_libraries"):
        pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    assert not any("CREATE EXTENSION" in c for c in executor.commands)


def test_the_suggested_setting_keeps_what_is_already_loaded():
    """Replacing the value rather than extending it would unload spock."""
    plan = plan_with(pg_extensions=pg_extensions.parse("pgedge-lolor"))
    executor = FakeExecutor(replies={
        "SHOW shared_preload_libraries": (True, "spock\n"),
    })

    with pytest.raises(RuntimeError) as raised:
        pg_extensions.create_on_node(executor, plan, plan.node("n1"))

    assert "shared_preload_libraries=spock,lolor" in str(raised.value)


# ---------------------------------------------------------------------------
# lolor's node range
# ---------------------------------------------------------------------------


def test_lolors_node_range_is_the_four_bits_it_actually_has():
    """It is encoded in the four low bits of every large-object OID, so 1-15."""
    assert pg_extensions.CATALOG["lolor"].guc_max == 15


def test_a_cluster_too_large_for_lolor_is_refused():
    selections = pg_extensions.parse("pgedge-lolor")

    with pytest.raises(ValueError, match="1..15"):
        pg_extensions.validate(selections, "17", node_count=16)
    assert pg_extensions.validate(selections, "17", node_count=15) is True


def test_a_node_name_outside_the_range_falls_back_to_position():
    """n20 would otherwise be handed 20, which lolor cannot store."""
    plan = plan_with(("n14", "n20"))

    ids = [pg_extensions.node_id(plan, n) for n in plan.spock_nodes]

    assert ids == [1, 2]
    assert all(value <= 15 for value in ids)


def test_names_inside_the_range_still_use_their_number():
    plan = plan_with(("n1", "n3"))

    assert [pg_extensions.node_id(plan, n) for n in plan.spock_nodes] == [1, 3]


# ---------------------------------------------------------------------------
# a node joining a cluster that already has lolor
# ---------------------------------------------------------------------------


def test_what_a_provider_actually_has_is_probed_not_assumed():
    """The plan says what was asked for; the provider says what is there, and
    the two differ when an extension was created by hand or the state predates
    it being recorded."""
    plan = plan_with()
    executor = FakeExecutor(replies={
        "FROM pg_extension\nWHERE extname IN": (True, "lolor,snowflake\n"),
        "FROM pg_extension": (True, "lolor,snowflake\n"),
    })

    assert pg_extensions.installed_on(executor, plan, plan.node("n1")) == \
        ["lolor", "snowflake"]


def test_a_provider_with_nothing_installed_reports_nothing():
    plan = plan_with()
    executor = FakeExecutor(replies={"FROM pg_extension": (True, "\n")})

    assert pg_extensions.installed_on(executor, plan, plan.node("n1")) == []


def test_a_selection_can_be_built_for_something_already_there():
    assert pg_extensions.selection_for("lolor") == {
        "name": "lolor", "mode": "packages", "ref": ""}
    assert pg_extensions.selection_for("pgedge-lolor")["name"] == "lolor"


def test_the_preloaded_libraries_of_a_node_can_be_read():
    plan = plan_with()
    executor = FakeExecutor(replies={
        "SHOW shared_preload_libraries": (True, "spock, lolor\n")})

    assert pg_extensions.preloaded_libraries(executor, plan, plan.node("n1")) \
        == ["spock", "lolor"]


def test_add_node_decides_the_preload_before_it_configures_the_node():
    """shared_preload_libraries is read at startup, so it has to be settled
    before the node is written and started — not after it has joined."""
    from pathlib import Path

    source = Path("deployment/add_node.py").read_text()
    probe = source.index("pg_extensions.installed_on(")
    config = source.index("patroni_management.write_config(executor, plan, node")
    crosswire = source.index("spock_management.add_node(")

    assert probe < config < crosswire


def test_add_node_checks_the_preload_before_joining_not_during():
    """A failure inside zodan leaves the node half-registered; a failure before
    it leaves the node merely started."""
    from pathlib import Path

    source = Path("deployment/add_node.py").read_text()
    check = source.index("pg_extensions.preloaded_libraries(executor, plan, node)")
    crosswire = source.index("spock_management.add_node(")

    assert check < crosswire


def test_what_the_join_requires_is_created_before_it():
    """zodan refuses a node that lacks an extension whose tables the source
    replicates: "Please run CREATE EXTENSION lolor on the new node first"."""
    from pathlib import Path

    source = Path("deployment/add_node.py").read_text()
    prejoin = source.index("pg_extensions.required_before_join(")
    crosswire = source.index("spock_management.add_node(")

    assert prejoin < crosswire


def test_everything_else_is_still_created_after_the_join():
    """The structure sync has its say first; the step afterwards finds what it
    created and only assigns identities."""
    from pathlib import Path

    source = Path("deployment/add_node.py").read_text()
    crosswire = source.index("spock_management.add_node(")
    after = source.index("pg_extensions.create_on_node(", crosswire)

    assert crosswire < after


def test_a_source_replicating_lolor_tables_makes_it_required():
    """spock.tables with a set_name is what zodan itself counts. Spock >= 5.1
    (here a 6.0.0 source) asks for the extension before the join."""
    plan = plan_with(spock_major="60")
    executor = loaded(**{
        "extversion FROM pg_extension": (True, "6.0.0\n"),
        "SELECT 1 FROM pg_extension": (True, "1\n"),
        "FROM spock.tables WHERE nspname": (True, "2\n"),
    })

    needed = pg_extensions.required_before_join(executor, plan, plan.node("n1"))

    assert [item["name"] for item in needed] == ["lolor"]


def test_a_source_without_lolor_requires_nothing_before_the_join():
    plan = plan_with(spock_major="60")
    executor = loaded(**{
        "extversion FROM pg_extension": (True, "6.0.0\n"),
        "SELECT 1 FROM pg_extension": (True, ""),
    })

    assert pg_extensions.required_before_join(executor, plan,
                                              plan.node("n1")) == []


def test_spock_5_0_creates_lolor_after_the_join_not_before():
    """Spock 5.0.x's zodan *refuses* a joiner that already carries lolor
    ("Database ... has the lolor extension installed or remaining lolor
    data"). So nothing is required before the join there, even when the source
    is replicating lolor's tables -- the extension is created afterwards, like
    a fresh deployment does. Regression for an add-node that created lolor
    first and was rejected by zodan."""
    plan = plan_with(spock_major="50")
    executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.0.15\n"),
        "SELECT 1 FROM pg_extension": (True, "1\n"),
        "FROM spock.tables WHERE nspname": (True, "2\n"),
    })

    assert pg_extensions.required_before_join(executor, plan,
                                              plan.node("n1")) == []


def test_spock_5_1_requires_lolor_before_the_join_despite_a_spock50_label():
    """Spock 5.1.0 reversed 5.0's rule: its structure synchronization can no
    longer create lolor, so zodan now *requires* CREATE EXTENSION lolor on the
    new node before the join ("This version of lolor cannot be created by the
    structure synchronization"). The cluster is still labelled spock50, so the
    decision must come from the live version, not the label.
    Regression for an add-node that left lolor until after the cross-wire on a
    5.1.0 cluster and was rejected by zodan's prerequisite check."""
    plan = plan_with(spock_major="50")
    executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.1.0\n"),
        "SELECT 1 FROM pg_extension": (True, "1\n"),
        "FROM spock.tables WHERE nspname": (True, "2\n"),
    })

    needed = pg_extensions.required_before_join(executor, plan, plan.node("n1"))

    assert [item["name"] for item in needed] == ["lolor"]


def test_a_5_1_joiner_onto_a_5_0_source_needs_lolor_before_the_join():
    """The direction comes from the *joining* node, not the source. A 5.1.0
    node joining a 5.0.15 source (lolor replicating) must get CREATE EXTENSION
    lolor before the cross-wire, because `spock.add_node` runs on the joiner
    and it is the joiner's 5.1.0 zodan that refuses otherwise ("Please run
    CREATE EXTENSION lolor on the new node first"). The source's 5.0.15 alone
    would have said "after" -- and did, which is the bug this is a regression
    for. Mirrors the 2-node pg16/spock5.0.15 cluster + pg17/spock5.1.0 n3."""
    plan = plan_with(spock_major="50")
    # The source (n1) runs 5.0.15 and is replicating lolor's tables.
    source_executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.0.15\n"),
        "SELECT 1 FROM pg_extension": (True, "1\n"),
        "FROM spock.tables WHERE nspname": (True, "2\n"),
    })
    # The joiner (n3) runs 5.1.0 -- spock is created on it before the join.
    joiner_executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.1.0\n"),
    })

    needed = pg_extensions.required_before_join(
        source_executor, plan, plan.node("n1"),
        joiner_executor, plan.node("n2"))

    assert [item["name"] for item in needed] == ["lolor"]


def test_a_5_0_joiner_onto_a_5_1_source_creates_lolor_after_the_join():
    """The reverse mixed case: a 5.0.x joiner's zodan *refuses* a joiner that
    already carries lolor, so even against a 5.1.0 source nothing is required
    before the join -- lolor is created afterwards. The joiner's version, not
    the source's, decides."""
    plan = plan_with(spock_major="50")
    source_executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.1.0\n"),
        "SELECT 1 FROM pg_extension": (True, "1\n"),
        "FROM spock.tables WHERE nspname": (True, "2\n"),
    })
    joiner_executor = loaded(**{
        "extversion FROM pg_extension": (True, "5.0.15\n"),
    })

    assert pg_extensions.required_before_join(
        source_executor, plan, plan.node("n1"),
        joiner_executor, plan.node("n2")) == []


def test_an_unreadable_spock_version_falls_back_to_the_major_label():
    """When the live version cannot be read, the coarse spock_major label
    decides: 60+ wants lolor before the join, 50 keeps the 5.0.x behaviour."""
    before = plan_with(spock_major="60")
    after = plan_with(spock_major="50")
    reads = {"extversion FROM pg_extension": (True, ""),      # unreadable version
             "SELECT 1 FROM pg_extension": (True, "1\n"),
             "FROM spock.tables WHERE nspname": (True, "2\n")}

    assert [i["name"] for i in pg_extensions.required_before_join(
        loaded(**reads), before, before.node("n1"))] == ["lolor"]
    assert pg_extensions.required_before_join(
        loaded(**reads), after, after.node("n1")) == []


def test_the_replicated_table_count_is_read_from_spock_not_guessed():
    plan = plan_with()
    executor = loaded(**{"FROM spock.tables WHERE nspname": (True, "3\n")})

    assert pg_extensions.replicated_tables_in(
        executor, plan, plan.node("n1"), "lolor") == 3


def test_an_unreadable_count_is_treated_as_none():
    plan = plan_with()
    executor = loaded(**{"FROM spock.tables WHERE nspname": (False, "boom")})

    assert pg_extensions.replicated_tables_in(
        executor, plan, plan.node("n1"), "lolor") == 0


def test_only_lolor_is_required_before_a_join():
    """snowflake generates ids and ACE runs outside the database; neither has
    tables the source replicates."""
    assert pg_extensions.JOIN_REQUIRES == ("lolor",)


# ---------------------------------------------------------------------------
# the Go a project actually requires
# ---------------------------------------------------------------------------


def test_the_required_go_is_read_from_go_mod_not_guessed():
    """A constant here is a guess about someone else's repository and drifts
    the moment they raise theirs."""
    executor = FakeExecutor(replies={"grep -m1": (True, "go 1.26.10\n")})

    assert pg_extensions.go_requirement(executor, "/build/ace") == "1.26.10"


def test_a_checkout_with_no_go_mod_reports_nothing():
    executor = FakeExecutor(replies={"grep -m1": (False, "")})

    assert pg_extensions.go_requirement(executor, "/build/ace") == ""


def test_a_distribution_go_that_is_new_enough_is_kept():
    """Rocky 9 ships one; where it came from does not matter, only whether it
    satisfies go.mod."""
    executor = FakeExecutor(replies={
        "go version": (True, "go version go1.26.12 linux/amd64")})

    assert pg_extensions.ensure_go(executor, minimum="1.26.10") == "1.26.12"
    assert not any("go.dev/dl" in c for c in executor.commands)


def test_a_distribution_go_that_is_too_old_is_replaced():
    """The exact case from a real run: Red Hat's 1.26.7 against ACE's 1.26.10.
    A patch-level comparison is the whole point — 1.26.7 looks new enough
    until the third component is compared as a number."""
    executor = FakeExecutor(replies={
        "go version": (True,
                       "go version go1.26.7 (Red Hat 1.26.7-2.el9_8) linux/amd64")})

    assert pg_extensions.ensure_go(executor, minimum="1.26.10") == "1.26.10"
    assert any("go1.26.10.linux-amd64.tar.gz" in c for c in executor.commands)


def test_the_version_installed_is_the_one_go_mod_asked_for():
    executor = FakeExecutor(replies={"go version": (False, "")})

    pg_extensions.ensure_go(executor, minimum="1.27.3")

    assert any("go1.27.3.linux-amd64" in c for c in executor.commands)


def test_a_project_asking_for_less_than_our_floor_still_gets_the_floor():
    """The floor is what an unreadable go.mod falls back to; it should not
    drag a host backwards either."""
    executor = FakeExecutor(replies={"go version": (False, "")})

    pg_extensions.ensure_go(executor, minimum="1.20.0")

    assert any(f"go{pg_extensions.GO_VERSION}.linux" in c
               for c in executor.commands)


def test_patch_levels_compare_as_numbers_not_strings():
    """'1.26.7' > '1.26.10' as text, which is exactly the comparison that let
    a too-old Go through."""
    assert pg_extensions._go_number("1.26.10") > pg_extensions._go_number("1.26.7")
    assert pg_extensions._go_number("1.26") == (1, 26, 0)


def test_the_build_lets_go_fetch_its_own_toolchain():
    """Red Hat's packages default GOTOOLCHAIN to `local`, which turns a
    version Go could have downloaded into a build failure."""
    executor = FakeExecutor(replies={
        "grep -m1": (True, "go 1.26.10\n"),
        "go version": (True, "go version go1.26.10 linux/amd64"),
    })

    pg_extensions.build(executor, pg_extensions.CATALOG["ace"], "main",
                        "/usr/pgsql-17/bin")

    command = next(c for c in executor.commands if "go build" in c)
    assert "GOTOOLCHAIN=auto" in command
