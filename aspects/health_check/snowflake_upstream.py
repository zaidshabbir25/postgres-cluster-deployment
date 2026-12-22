#!/usr/bin/env python3
"""snowflake's own regression suite, fetched fresh at the cluster's ref.

Upstream's `make installcheck`: the pg_regress cases that convert sequences
and repair them. Unlike lolor's Makefile, snowflake's does not ask for a
scratch instance, and a bare `installcheck` would drop and create a database
on whichever server answers — here, a node of the cluster. So
`--temp-instance` is passed to pg_regress from this side, and the cases run in
an instance of their own with the installed snowflake library.

The in-tree `snowflake` suite covers what this cannot: ids from different
nodes meeting in one table. Asking for `snowflake` runs both.
"""

import shlex

from aspects.health_check.runner import PgRegressSuite


class SnowflakeUpstreamSuite(PgRegressSuite):
    name = "snowflake-upstream"
    scope = ("a scratch instance on the host, with the snowflake library the "
             "nodes run")

    @property
    def repo(self):
        from aspects import repositories
        return repositories.repo_for("snowflake")

    def environment(self, plan, node):
        env = super().environment(plan, node)
        # Without this pg_regress uses a running server.
        env["EXTRA_REGRESS_OPTS"] = "--temp-instance=./tmp_check"
        return env

    def missing_requirements(self, executor, plan, node):
        missing = super().missing_requirements(executor, plan, node)
        _, pkglibdir = executor.try_run(
            f"{shlex.quote(node.bin_dir)}/pg_config --pkglibdir 2>/dev/null",
            node=node.name)
        module = f"{pkglibdir.strip() or '/unknown'}/snowflake.so"
        found, _ = executor.try_run(f"test -f {shlex.quote(module)}",
                                    node=node.name)
        if not found:
            missing.append(f"the installed snowflake library at {module}")
        return missing
