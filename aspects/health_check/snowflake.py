#!/usr/bin/env python3
"""snowflake's health check, written for a cluster that is already running.

Upstream has a harness for a two-node cluster, `test/runner.py`, and this
module used to drive it. It cannot give a verdict here:

  * it exits before the first test when the cluster's ports are in use, which
    on a deployed cluster they always are;
  * its cases shell out to the pgEdge CLI (`spock sequence-convert`) in the
    CLI's own directory layout, which these hosts do not have;
  * they end in `util_test.EXIT_FAIL` without calling it, so a case that found
    a problem exits 0 like one that did not.

So the cases here are our own, on the same terms as spock's and lolor's: is
the extension there and does each node mint ids as itself, and do ids minted
on every node at the same moment stay unique once the rows meet. They touch
nothing but a `snowflake_regress` schema.

Converting an existing sequence is left to upstream's own cases
(`snowflake-upstream`, in a scratch instance): it alters a table on a live
cluster, and a conversion a peer rejects stops replication.
"""

from pathlib import Path

from aspects.health_check.runner import InTreeSuite, extension_present

SUITE_DIR = Path(__file__).resolve().parent / "suites" / "snowflake"
SQL_DIR = SUITE_DIR / "sql"
EXPECTED_DIR = SUITE_DIR / "expected"

#: The schema the cases work in. Created by 03 and dropped by 04.
SCHEMA = "snowflake_regress"


class SnowflakeSuite(InTreeSuite):
    name = "snowflake"
    suite_dir = SUITE_DIR
    settings_prefix = "snowflake_regress"

    def missing_requirements(self, executor, plan, node):
        missing = super().missing_requirements(executor, plan, node)
        if not extension_present(executor, plan, node, "snowflake"):
            missing.append(f"the snowflake extension in {plan.db_name} "
                           f"on {node.name}")
        if len(plan.spock_nodes) < 2:
            missing.append("two Spock nodes (one node's ids have nothing to "
                           "collide with)")
        return missing
