#!/usr/bin/env python3
"""End-to-end cluster deployment.

The order below is not arbitrary; each step depends on the one before it:

  prerequisites  -> a usable package manager and no PGDG shadowing pgEdge
  packages       -> spock.so must exist before Patroni bootstraps, because the
                    bootstrap sets shared_preload_libraries = spock
  auth           -> .pgpass must exist before anything runs psql
  etcd           -> Patroni cannot elect a leader without a DCS
  patroni leaders-> a standby clones from a running leader, so leaders first
  patroni standbys
  spock crosswire-> needs every Spock node up and reachable from its peers
  verification   -> the deployment is not done until replication is proven

Every step is recorded in the run's step timeline whether it passes or fails, so
a partial deployment still produces a report that says how far it got.
"""

import time
import traceback

from aspects import (
    auth_setup,
    configure_repository,
    etcd_management,
    health,
    inventory,
    package_management,
    patroni_management,
    pg_instance,
    pg_extensions,
    pg_server_management,
    platform_detect,
    prereq_setup,
    setup_report,
    source_build,
    spock_management,
    state,
)
from aspects.logging_setup import RunLogger, new_run_id
from aspects.ssh_executor import build_executor
from deployment import topology


class DeploymentFailed(RuntimeError):
    """Raised when a step that the rest of the deployment depends on fails."""


class Cancelled(RuntimeError):
    """The operator declined at the confirmation prompt."""


class ClusterDeployer:
    def __init__(self, plan, run_logger=None, clean=False, skip_verify=False,
                 confirm=None):
        self.plan = plan
        self.log = run_logger or RunLogger(new_run_id(plan.cluster_name))
        self.plan.run_id = self.log.run_id
        self.clean = clean
        self.skip_verify = skip_verify
        # Asked after the summary is on screen, so the answer is given with
        # the whole plan visible rather than from memory of a flag.
        self.confirm = confirm

        self.executors = {}
        self.results = {}
        self.warnings = []

    # ------------------------------------------------------------------
    # Executor plumbing
    # ------------------------------------------------------------------

    def executor_for_host(self, host_name):
        if host_name not in self.executors:
            host = self.plan.host(host_name)
            executor = build_executor(
                {
                    "name": host.name,
                    "host": host.address,
                    "username": host.username,
                    "key_file": host.key_file,
                    "port": host.port,
                    "local": host.local,
                },
                run_logger=self.log,
            )
            executor.connect()
            self.executors[host_name] = executor
        return self.executors[host_name]

    def executor_for_node(self, node):
        return self.executor_for_host(node.host)

    def close(self):
        for executor in self.executors.values():
            try:
                executor.close()
            except Exception:
                pass
        self.executors.clear()

    # ------------------------------------------------------------------
    # Step wrapper
    # ------------------------------------------------------------------

    def _step(self, name, detail, function, required=True):
        """Run one step, recording its outcome.

        A failed required step aborts the deployment; a failed optional step is
        recorded as a warning and the run continues.
        """
        self.log.step_start(name, detail)
        try:
            message = function()
            self.log.step_end("passed", message or "")
            return True
        except Exception as exc:
            lines = [l for l in str(exc).strip().splitlines() if l.strip()]
            summary = lines[0] if lines else repr(exc)
            self.log.step_end("failed", summary)
            # The rest of the message is usually the service's own log, which
            # is the part that says why. Showing its tail here saves a trip to
            # the log file for the common failures.
            for line in lines[1:][-12:]:
                self.log.info(f"      {line}")
            self.log.debug(traceback.format_exc())
            if required:
                raise DeploymentFailed(f"{name}: {summary}") from exc
            self.warnings.append(f"{name}: {summary}")
            return False

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def step_connect(self):
        """Reach every host and record what it is running."""
        detected = []
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            info = platform_detect.detect(executor)
            # Patroni will not advertise a loopback name to its peers, so a
            # host listed as localhost still needs a real address.
            advertise = platform_detect.advertise_for(executor, host.address)
            bin_dir = topology.apply_platform(self.plan, host, info,
                                              advertise_address=advertise)
            detected.append(f"{host.name}={info['family']} ({info['pretty']})")
            self.log.info(f"    {host.name}: {info['pretty']} {info['arch']} "
                          f"-> binaries in {bin_dir}")
            if advertise != host.address:
                self.log.info(f"    {host.name}: advertising {advertise} to "
                              f"Patroni peers (listed as {host.address})")

        # etcd's client URLs are built from the advertise addresses, which only
        # exist once the hosts have been probed.
        self.plan.etcd_endpoints = etcd_management.endpoints(self.plan.etcd_hosts)

        families = {host.family for host in self.plan.hosts}
        if len(families) > 1:
            self.warnings.append(
                f"mixed platform families in one cluster ({', '.join(sorted(families))}) "
                f"— supported, but package versions may differ between nodes"
            )
        return "; ".join(detected)

    def step_clean(self):
        """Remove the previous deployment's state so this run starts fresh."""
        planned = {node.name for node in self.plan.nodes}
        leftovers = []

        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)

            for node in self.plan.nodes_on(host.name):
                if self.plan.uses_patroni:
                    patroni_management.stop(executor, node.name)
                elif node.bin_dir:
                    pg_instance.stop(executor, self.plan, node)

            # Instances this deployment does not know about — a standby from an
            # earlier run, say — must go before etcd is purged. They are still
            # running, and a surviving one re-registers as its scope's leader
            # the moment the DCS comes back, leaving the node that should lead
            # that scope stuck as its replica.
            for unit in patroni_management.installed_units(executor, node=host.name):
                name = patroni_management.unit_node_name(unit)
                if name in planned:
                    continue
                patroni_management.remove_instance(
                    executor, name, data_root=self.plan.data_root, node=host.name
                )
                leftovers.append(f"{name} on {host.name}")
                self.log.warn(
                    f"{host.name}: removed leftover Patroni instance {name} "
                    f"from an earlier deployment"
                )

            if host.is_etcd_member:
                etcd_management.purge(executor, node=host.name)

            for node in self.plan.nodes_on(host.name):
                executor.try_run(f"rm -rf {node.data_dir}", node=node.name)
                executor.try_run(f"rm -f {node.config_file}", node=node.name)

        if self.plan.uses_patroni:
            message = ("previous Patroni instances stopped, data directories "
                       "and etcd state removed")
        else:
            message = "previous servers stopped and data directories removed"
        if leftovers:
            message += f"; removed {len(leftovers)} leftover instance(s): " \
                       f"{', '.join(leftovers)}"
        return message

    def step_prerequisites(self):
        messages = []
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            info, message = prereq_setup.install_prerequisites(executor, node=host.name)
            host.platform = info
            messages.append(f"{host.name}: {message}")
            self.log.info(f"    {host.name}: {message}")
        return "; ".join(messages)

    def step_repository(self):
        messages = []
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            message = configure_repository.configure(
                executor, host.family, self.plan.repo_channel, node=host.name
            )
            messages.append(f"{host.name}: {message}")
            self.log.info(f"    {host.name}: {message}")
        return f"channel={self.plan.repo_channel} on {len(self.plan.hosts)} host(s)"

    def step_install_server(self):
        """Install PostgreSQL + Spock (+ contrib for dblink)."""
        installed = {}
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            packages = platform_detect.server_packages(
                host.family, self.plan.pg_major, self.plan.spock_major
            )
            self.log.info(f"    {host.name}: installing {', '.join(packages)}")
            names, _ = package_management.install(
                executor, host.family, packages, node=host.name
            )
            installed[host.name] = names

            version = pg_server_management.server_version(
                executor, host.bin_dir, node=host.name
            )
            if not version:
                raise RuntimeError(
                    f"{host.name}: no PostgreSQL server found at {host.bin_dir} "
                    f"after installing {', '.join(packages)}"
                )
            if not self.plan.pg_version:
                self.plan.pg_version = version
            for node in self.plan.nodes_on(host.name):
                node.pg_version = version
            self.log.info(f"    {host.name}: PostgreSQL {version}")

        self._record_package_inventory()
        return f"PostgreSQL {self.plan.pg_version} + spock{self.plan.spock_major}"

    def step_install_patroni(self):
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            packages = list(platform_detect.patroni_packages(host.family))
            # etcd is only needed where a member actually runs, but etcdctl is
            # how every host queries DCS health, so install the package widely.
            self.log.info(f"    {host.name}: installing {', '.join(packages)}")
            package_management.install(executor, host.family, packages, node=host.name)

        self._record_package_inventory()
        return f"Patroni and etcd installed on {len(self.plan.hosts)} host(s)"

    def step_source_build(self):
        """Build PostgreSQL and Spock from source on every host."""
        details = {}
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            self.log.info(f"    {host.name}: starting source build (this takes a while)")
            details[host.name] = source_build.build_host(
                executor, host, self.plan, run_logger=self.log
            )

            version = pg_server_management.server_version(
                executor, host.bin_dir, node=host.name
            )
            if not version:
                raise RuntimeError(
                    f"{host.name}: built PostgreSQL is not runnable at {host.bin_dir}"
                )
            if not self.plan.pg_version:
                self.plan.pg_version = version
            for node in self.plan.nodes_on(host.name):
                node.pg_version = version

        self.results["source_build"] = details
        return f"built PostgreSQL {self.plan.pg_version} and Spock from source"

    def step_pg_extensions(self):
        """Install the optional extensions on every host.

        Packaged ones come from the same pgEdge channel as the server; source
        ones are cloned at the branch or tag asked for and built with PGXS
        against whichever PostgreSQL this host ended up with. Nothing is
        created in a database yet — the servers are not running at this point.
        """
        selections = list(self.plan.pg_extensions)
        details = {host.name: {"packages": [], "built": {}, "tools": {}}
                   for host in self.plan.hosts}
        kept, failed = [], {}

        # Each optional component is isolated: if its build or package install
        # fails on any host, it is skipped and dropped from the plan, and the
        # deployment carries on to cross-wiring. An add-on the operator asked
        # for is not worth failing a whole cluster over — and leaving it in the
        # plan would then break the later CREATE EXTENSION step too.
        for item in selections:
            spec = pg_extensions.CATALOG[item["name"]]
            try:
                for host in self.plan.hosts:
                    executor = self.executor_for_host(host.name)
                    installed = pg_extensions.install_packages(
                        executor, host.family, [item], self.plan.pg_major,
                        node=host.name, run_logger=self.log,
                    )
                    built = pg_extensions.build_on_host(
                        executor, self.plan, host, [item], run_logger=self.log
                    )
                    tools = pg_extensions.tool_versions(
                        executor, selections=[item], node=host.name
                    )
                    for name, version in tools.items():
                        self.log.info(
                            f"    {host.name}: {name} {version or 'installed'}")
                    details[host.name]["packages"] += installed
                    details[host.name]["built"].update(built)
                    details[host.name]["tools"].update(tools)
                kept.append(item)
            except Exception as exc:        # noqa: BLE001 — isolate the add-on
                failed[spec.name] = str(exc).strip()
                self.log.warn(
                    f"    {spec.name}: install/build failed — skipping this "
                    f"optional component and continuing the deployment.\n"
                    f"      {str(exc).strip()[:600]}"
                )
                self.warnings.append(
                    f"{spec.name} was skipped: its install/build failed. The "
                    f"cluster was deployed without it; add it later with "
                    f"--add-component once the cause is fixed."
                )

        # Downstream steps (create, replicate, saved state) read the plan, so
        # dropping the failures here is what makes them skip cleanly.
        self.plan.pg_extensions = kept
        self.results["pg_extensions"] = details
        self.results["pg_extensions_skipped"] = failed
        self._record_package_inventory()

        summary = ", ".join(
            f"{item['name']} ({item['mode']}"
            + (f"@{item['ref']}" if item.get("ref") else "") + ")"
            for item in kept
        ) or "none"
        if failed:
            summary += " — skipped (install failed): " + ", ".join(sorted(failed))
        return summary

    def step_create_pg_extensions(self):
        """CREATE EXTENSION on every node, then set each node's identity GUC.

        After cross-wiring, not before. zodan's add_node verifies the node it
        is joining is clean: a database carrying the lolor schema — or any user
        table at all — is refused outright, so creating these first makes the
        cluster impossible to wire together. Replication then carries the
        extension's own DDL between nodes, and CREATE EXTENSION IF NOT EXISTS
        is what makes that harmless here.
        """
        created = {}
        for node in self.plan.spock_nodes:
            executor = self.executor_for_node(node)
            created[node.name] = pg_extensions.create_on_node(
                executor, self.plan, node, run_logger=self.log
            )
            versions = pg_extensions.installed_versions(executor, self.plan, node)
            for name, value in versions.items():
                self.results.setdefault("extension_versions", {}).setdefault(
                    name, value)
            self.log.info(
                f"    {node.name}: "
                + ", ".join(f"{name} {version or 'unknown'}"
                            for name, version in versions.items())
            )

        # Two nodes sharing an identity generate colliding ids with nothing to
        # detect it, so confirm the servers really report distinct values
        # rather than trusting that the ALTER SYSTEM landed.
        identities = {}
        for node in self.plan.spock_nodes:
            identities[node.name] = pg_extensions.node_identities(
                self.executor_for_node(node), self.plan, node
            )
        for guc in {key for values in identities.values() for key in values}:
            seen = {}
            for name, values in identities.items():
                seen.setdefault(values.get(guc), []).append(name)
            clashes = {value: names for value, names in seen.items()
                       if value and len(names) > 1}
            if clashes:
                raise RuntimeError(
                    f"{guc} is not unique across the cluster: "
                    + "; ".join(f"{value} on {', '.join(names)}"
                                for value, names in clashes.items())
                    + " — ids generated on those nodes would collide"
                )
        self.results["pg_extension_identities"] = identities

        self.results["pg_extension_versions"] = created
        names = ", ".join(sorted({n for names in created.values() for n in names}))
        return f"{names} created on {len(self.plan.spock_nodes)} node(s)"

    def _in_database_extensions(self):
        """The selections that are created inside a database.

        ACE is a tool beside the cluster, not an extension in it: a cluster
        that asked only for ACE has nothing to create and no node identity to
        assign, so that whole step does not apply.
        """
        return [item for item in self.plan.pg_extensions
                if not pg_extensions.CATALOG[item["name"]].is_tool]

    def step_replicate_extension_tables(self):
        """Put lolor's tables into a replication set.

        Only meaningful after cross-wiring, because that is when a replication
        set exists. Without it lolor is installed and inert: large objects land
        in lolor.pg_largeobject and go nowhere, which is the one thing lolor
        exists to fix.
        """
        added, problems = [], []
        for node in self.plan.spock_nodes:
            executor = self.executor_for_node(node)
            node_added, node_problems = pg_extensions.replicate_tables(
                executor, self.plan, node, run_logger=self.log
            )
            added += node_added
            problems += node_problems
        if problems:
            self.log.warn("; ".join(problems))
        if not added:
            return "no extension tables need replicating"
        return f"{len(added)} table(s) added to the default replication set"

    def step_auth(self):
        """Passwordless psql everywhere: .pgpass, pg_service.conf, PATH."""
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            message = auth_setup.configure_host(
                executor, host.family, self.plan.nodes,
                self.plan.db_user, self.plan.db_password, self.plan.db_name,
                host.bin_dir, node=host.name,
            )
            self.log.info(f"    {host.name}: {message}")
        return (
            f"psql runs without a password on all hosts; nodes also reachable as "
            f"`psql service=<node>`"
        )

    def step_etcd(self):
        members = self.plan.etcd_hosts
        _, note = etcd_management.select_members(self.plan.hosts)
        self.log.info(f"    {note}")

        # A source build installs its own etcd unit, which reads YAML on both
        # families; package mode must match each family's packaged unit instead.
        config_format = "yaml" if self.plan.deploy_mode == "source" else None

        for host in members:
            executor = self.executor_for_host(host.name)
            path = etcd_management.configure(
                executor, host, members, self.plan.cluster_name, node=host.name,
                config_format=config_format,
            )
            self.log.info(f"    {host.name}: etcd config written to {path}")

        # Members must all be launched before any of them can form a quorum, so
        # start them all and only then wait for health.
        for host in members:
            executor = self.executor_for_host(host.name)
            etcd_management.start(executor, host, members, node=host.name)
            self.log.info(f"    {host.name}: etcd running")

        first = self.executor_for_host(members[0].name)
        status = etcd_management.cluster_status(first, members, node=members[0].name)
        if not status["ok"]:
            raise RuntimeError(
                f"etcd has no quorum: {status['healthy_count']}/{status['member_count']} "
                f"members healthy\n{status['health']}"
            )
        self.results["etcd"] = status
        return (
            f"{status['healthy_count']}/{status['member_count']} members healthy at "
            f"{', '.join(self.plan.etcd_endpoints)}"
        )

    def step_patroni_config(self):
        for node in self.plan.nodes:
            executor = self.executor_for_node(node)
            patroni_management.write_config(executor, self.plan, node,
                                            run_logger=self.log)
            unit = patroni_management.write_service_unit(executor, self.plan, node)
            self.log.info(f"    {node.name}: {node.config_file} and {unit}")
            problem = patroni_management.validate_config(executor, self.plan, node)
            if problem:
                self.log.warn(f"{node.name}: patroni --validate-config says:\n{problem}")
            # Not advisory: Patroni and PostgreSQL run as this user, so a
            # binary it cannot execute means the node can never start.
            blockers = patroni_management.check_binaries(executor, self.plan, node)
            if blockers:
                raise RuntimeError(
                    f"{node.name}: the {self.plan.db_user} user cannot run the "
                    f"binaries Patroni needs\n" + "\n".join(blockers)
                )
        return f"configuration written for {len(self.plan.nodes)} node(s)"

    def step_start_leaders(self):
        """Bootstrap each Spock node as the leader of its own scope."""
        leaders = self.plan.spock_nodes

        for node in leaders:
            executor = self.executor_for_node(node)
            if self.clean:
                # A reused scope name inherits the old cluster's leader key and
                # system identifier, and every new member then refuses to start.
                patroni_management.remove_scope(executor, node, node_name=node.name)
            conflict = patroni_management.port_conflict(executor, node)
            if conflict:
                self.log.warn(f"{node.name}: {conflict}")
            message = patroni_management.start(executor, self.plan, node,
                                               run_logger=self.log)
            self.log.info(f"    {node.name}: {message}")

        failures = []
        for node in leaders:
            executor = self.executor_for_node(node)
            ok, role, detail = patroni_management.wait_for_role(
                executor, node, ["Leader", "Master", "Primary"],
                timeout=420, run_logger=self.log,
            )
            if ok:
                self.log.info(f"    {node.name}: {role} of scope {node.scope}")
            else:
                logs = patroni_management.logs(executor, node.name)
                failures.append(f"{node.name} never became leader ({detail})\n{logs}")

        if failures:
            raise RuntimeError("\n\n".join(failures))
        return f"{len(leaders)} Spock node(s) bootstrapped as scope leaders"

    def step_start_standbys(self):
        standbys = self.plan.standby_nodes
        if not standbys:
            return "no standbys requested"

        for node in standbys:
            executor = self.executor_for_node(node)
            conflict = patroni_management.port_conflict(executor, node)
            if conflict:
                self.log.warn(f"{node.name}: {conflict}")
            message = patroni_management.start(executor, self.plan, node,
                                               run_logger=self.log)
            self.log.info(
                f"    {node.name}: {message} — cloning from {node.leader} "
                f"via pg_basebackup"
            )

        failures = []
        for node in standbys:
            executor = self.executor_for_node(node)
            # A clone copies the whole leader data directory, so this is the
            # slowest wait in the deployment.
            ok, role, detail = patroni_management.wait_for_role(
                executor, node, ["Replica", "Sync Standby"],
                timeout=900, run_logger=self.log,
            )
            if ok:
                self.log.info(
                    f"    {node.name}: {role} in scope {node.scope} "
                    f"(following {node.leader})"
                )
            else:
                logs = patroni_management.logs(executor, node.name)
                failures.append(f"{node.name} never joined as a replica ({detail})\n{logs}")

        if failures:
            raise RuntimeError("\n\n".join(failures))

        for node in self.plan.spock_nodes:
            if node.standbys:
                self.log.info(f"    {patroni_management.describe_sync(self.plan, node)}")
        return (f"{len(standbys)} standby node(s) streaming from their leaders"
                f" ({self.plan.synchronous_mode} synchronous mode)")

    # --- the no-Patroni path --------------------------------------------

    def step_pg_config(self):
        """initdb every node and write its settings: what Patroni's bootstrap
        would have done, with nothing managing the result afterwards."""
        for node in self.plan.nodes:
            executor = self.executor_for_node(node)
            path = pg_instance.initialise(executor, self.plan, node,
                                          run_logger=self.log)
            self.log.info(f"    {node.name}: {node.data_dir} initialised, "
                          f"settings in {path}")
        return f"{len(self.plan.nodes)} node(s) initialised with pg_hba and GUCs"

    def step_start_servers(self):
        """Start every node with pg_ctl and wait until it takes writes."""
        for node in self.plan.nodes:
            executor = self.executor_for_node(node)
            conflict = pg_instance.port_conflict(executor, node)
            if conflict:
                self.log.warn(f"{node.name}: {conflict}")
            message = pg_instance.start(executor, self.plan, node,
                                        run_logger=self.log)
            self.log.info(f"    {node.name}: {message}")

        failures, servers = [], {}
        for node in self.plan.nodes:
            executor = self.executor_for_node(node)
            ok, detail = pg_instance.wait_for_primary(executor, self.plan, node,
                                                      timeout=180)
            servers[node.name] = {"port": node.pg_port, "ok": ok,
                                  "detail": detail}
            if ok:
                self.log.info(f"    {node.name}: {detail}")
            else:
                failures.append(
                    f"{node.name} did not come up ({detail})\n"
                    + pg_instance.logs(executor, self.plan, node, lines=40))
        self.results["servers"] = servers
        if failures:
            raise RuntimeError("\n\n".join(failures))
        return (f"{len(self.plan.nodes)} PostgreSQL server(s) accepting writes; "
                f"no Patroni, so nothing restarts a node that stops")

    def step_validate_patroni(self):
        problems, scopes = [], {}
        for scope, members in self.plan.scopes().items():
            leader = next(m for m in members if m.is_spock)
            executor = self.executor_for_node(leader)
            status = patroni_management.cluster_status(executor, leader,
                                                       node_name=leader.name)
            scopes[scope] = status

            expected = {m.name for m in members}
            seen = {m["name"] for m in status["members"]}
            if expected - seen:
                problems.append(
                    f"{scope}: members missing from the DCS: "
                    f"{', '.join(sorted(expected - seen))}"
                )
            if not status["leader"]:
                problems.append(f"{scope}: no leader")

            roles = ", ".join(
                f"{m['name']}={m['role']}/{m['state']}" for m in status["members"]
            )
            self.log.info(f"    {scope}: {roles}")

        self.results["scopes"] = scopes
        if problems:
            raise RuntimeError("; ".join(problems))
        return f"{len(scopes)} Patroni scope(s) healthy"

    def step_spock_extensions(self):
        for node in self.plan.spock_nodes:
            executor = self.executor_for_node(node)
            pg_server_management.wait_for_ready(
                executor, node.bin_dir, node.pg_port, self.plan.db_user,
                timeout=120, node=node.name,
            )
            extensions = spock_management.create_extensions(
                executor, self.plan, node, run_logger=self.log
            )
            version = spock_management.spock_version(executor, self.plan, node)
            self.results.setdefault("spock_versions", {})[node.name] = version
            self.log.info(
                f"    {node.name}: spock {version or 'unknown'} "
                f"({', '.join(extensions)})"
            )
        return f"spock and dblink created on {len(self.plan.spock_nodes)} node(s)"

    def step_load_zodan(self):
        """Install zodan's procedures on every Spock node.

        Loaded everywhere, not just where add_node runs, so any node can later
        run spock.health_check or add a further node without a reload.
        """
        # The branch this cluster's Spock came from, so the procedures match
        # the extension and not merely its major.
        branch = ((self.plan.source_build or {}).get("spock_branch")
                  or source_build.default_spock_branch(self.plan.spock_major))

        script = None
        for node in self.plan.spock_nodes:
            executor = self.executor_for_node(node)
            script = spock_management.load_zodan(
                executor, self.plan, node, run_logger=self.log, branch=branch
            )
            self.log.info(f"    {node.name}: zodan procedures loaded")
        # plan.zodan_sql stays whatever the caller set: it names a file in
        # configuration/spock, and storing a branch-fetched name here would
        # make every later lookup miss.
        return f"{script} loaded on {len(self.plan.spock_nodes)} node(s)"

    def step_crosswire(self):
        """Cross-wire every Spock node into the cluster, one join at a time."""
        spock_nodes = self.plan.spock_nodes
        if len(spock_nodes) < 2:
            return "single-node cluster — nothing to cross-wire"

        source = spock_nodes[0]
        joined = [source.name]

        for node in spock_nodes[1:]:
            executor = self.executor_for_node(node)
            ok, output = spock_management.add_node(
                executor, self.plan, source, node, run_logger=self.log
            )
            self.log.node(node.name, output)

            if ok is None:
                # zodan counted its subscriptions the moment it finished, and
                # the reverse one it had just created was still initializing.
                # Its own report says whether anything actually failed; if not,
                # the question is simply whether replication starts.
                summary = spock_management.parse_subscription_summary(output)
                if not spock_management.settled(output):
                    raise RuntimeError(
                        f"cross-wiring {node.name} via {source.name} failed "
                        f"(zodan reported {summary['problems']} subscription(s) "
                        f"with errors). Full zodan output is in "
                        f"{self.log.node_log_path(node.name)}"
                    )
                self.log.info(
                    f"    zodan reported {summary['replicating']}/"
                    f"{summary['total']} subscriptions replicating and no "
                    f"errors — waiting for the rest to start"
                )
                settled, detail = spock_management.wait_for_subscriptions(
                    self.executor_for_node, self.plan, [source, node],
                    run_logger=self.log,
                )
                if not settled:
                    raise RuntimeError(
                        f"{node.name} joined but its subscriptions never "
                        f"started replicating: {detail}. Full zodan output is "
                        f"in {self.log.node_log_path(node.name)}"
                    )
                ok = True

            if not ok:
                rate = spock_management.parse_success_rate(output)
                raise RuntimeError(
                    f"cross-wiring {node.name} via {source.name} failed"
                    + (f" (zodan success rate {rate}%)" if rate is not None else "")
                    + f". Full zodan output is in "
                      f"{self.log.node_log_path(node.name)}"
                )
            joined.append(node.name)
            self.log.info(
                f"    {node.name} joined — cluster is now "
                f"{' <-> '.join(joined)}"
            )
            # Spock's apply workers need a moment to settle before the next join
            # inspects the cluster.
            time.sleep(5)

        return f"{len(joined)} nodes cross-wired in a full mesh"

    def step_ddl_replication(self):
        """Confirm every node runs the settings the DCS was given.

        The DDL, conflict-logging and log-level settings were bootstrapped
        through the DCS, so this is a check, not a change. A node reporting
        something else means the DCS value did not take — the one thing a
        config file cannot tell you — and that is a failed deployment, not a
        note in the log.
        """
        fallbacks = []
        wrong = []
        for node in self.plan.spock_nodes:
            executor = self.executor_for_node(node)
            fallbacks += spock_management.enable_ddl_replication(
                executor, self.plan, node, run_logger=self.log
            )
            for guc, actual, wanted in spock_management.verify_gucs(
                    executor, self.plan, node):
                if guc in spock_management.DDL_REPLICATION_GUCS:
                    continue  # just handled above
                wrong.append(f"{node.name}: {guc} is {actual}, expected {wanted}")
        if wrong:
            raise RuntimeError(
                "settings bootstrapped through the DCS are not in effect — "
                + "; ".join(wrong)
            )
        count = len(spock_management.REQUIRED_GUCS)
        if fallbacks:
            return (f"{count} settings in effect on every Spock node; "
                    f"{len(set(fallbacks))} had to be set with ALTER SYSTEM")
        return (f"{count} settings in effect on every Spock node, from the "
                f"DCS: DDL replication, conflict logging, log level")

    def step_verify(self):
        """Prove replication actually works before calling the deployment done."""
        ok, findings = spock_management.verify_replication(
            self.executor_for_node, self.plan, run_logger=self.log
        )
        self.results["replication"] = findings
        if not ok:
            raise RuntimeError("; ".join(findings["problems"]))
        return (
            f"all {len(self.plan.spock_nodes)} Spock nodes see each other and "
            f"every subscription is replicating"
        )

    def step_snapshot(self):
        """Take the first health snapshot, which seeds the dashboard."""
        snapshot = health.snapshot(self.plan, run_logger=self.log)
        self.results["health"] = snapshot
        return (
            f"cluster status {snapshot['status']} — "
            f"{snapshot['summary']['nodes_ok']}/{snapshot['summary']['nodes']} "
            f"nodes ok"
        )

    def _record_package_inventory(self):
        packages = self.results.setdefault("packages", {})
        for host in self.plan.hosts:
            executor = self.executor_for_host(host.name)
            packages[host.name] = package_management.list_pgedge_packages(
                executor, host.family, node=host.name
            )

    # ------------------------------------------------------------------
    # Driver
    # ------------------------------------------------------------------

    def run(self):
        """Execute the deployment. Returns a result dict; never raises."""
        started = time.time()
        outcome = "succeeded"
        failure = None

        self.log.banner(f"Deploying cluster '{self.plan.cluster_name}'")
        for line in self.plan.summary_lines():
            self.log.info(line)

        if self.confirm is not None and not self.confirm(self.plan):
            self.log.info("")
            self.log.info("Cancelled — nothing was changed.")
            return {
                "outcome": "cancelled",
                "cluster": self.plan.cluster_name,
                "steps": [],
                "warnings": [],
                "log_dir": str(self.log.root),
                "plan": self.plan,
            }

        try:
            self._step("Connect to hosts",
                       f"{len(self.plan.hosts)} host(s) over SSH",
                       self.step_connect)

            if self.clean:
                self._step("Clean previous deployment",
                           ("stop Patroni, wipe data directories and etcd state"
                            if self.plan.uses_patroni
                            else "stop the servers and wipe data directories"),
                           self.step_clean, required=False)

            self._step("Install prerequisites",
                       "base tools, package manager preparation, PGDG muted",
                       self.step_prerequisites)

            if self.plan.deploy_mode == "source":
                self._step("Build PostgreSQL and Spock from source",
                           "patch, configure, make, install"
                           + ("; Patroni via pip, etcd from official release"
                              if self.plan.uses_patroni else ""),
                           self.step_source_build)
            else:
                self._step("Configure pgEdge repository",
                           f"channel {self.plan.repo_channel}",
                           self.step_repository)
                self._step("Install PostgreSQL and Spock packages",
                           f"pg{self.plan.pg_major} + spock{self.plan.spock_major} "
                           f"+ contrib (dblink)",
                           self.step_install_server)
                if self.plan.uses_patroni:
                    self._step("Install Patroni and etcd packages",
                               "high availability and the DCS behind it",
                               self.step_install_patroni)

            if self.plan.pg_extensions:
                self._step(
                    "Install optional extensions",
                    ", ".join(f"pgedge-{item['name']}"
                              for item in self.plan.pg_extensions),
                    self.step_pg_extensions)

            self._step("Set up passwordless psql",
                       ".pgpass, pg_service.conf and pg_hba for every node",
                       self.step_auth)

            if self.plan.uses_patroni:
                self._step("Configure and start etcd",
                           f"{len(self.plan.etcd_hosts)} member(s)",
                           self.step_etcd)

                self._step("Write Patroni configuration",
                           f"{len(self.plan.nodes)} node(s), "
                           f"{len(self.plan.scopes())} scope(s)",
                           self.step_patroni_config)

                self._step("Bootstrap Spock nodes with Patroni",
                           f"{len(self.plan.spock_nodes)} scope leader(s)",
                           self.step_start_leaders)

                if self.plan.standby_nodes:
                    self._step("Add standby nodes",
                               ", ".join(
                                   f"{n.name} follows {n.leader}"
                                   for n in self.plan.standby_nodes
                               ),
                               self.step_start_standbys)

                self._step("Validate Patroni cluster",
                           "every scope has a leader and all members are streaming",
                           self.step_validate_patroni)
            else:
                # No HA layer: the tool does what Patroni's bootstrap would
                # have done and then leaves the servers to themselves.
                self._step("Initialise PostgreSQL data directories",
                           f"{len(self.plan.nodes)} node(s): initdb, "
                           f"postgresql.conf and pg_hba from the plan",
                           self.step_pg_config)

                self._step("Start PostgreSQL servers",
                           "pg_ctl on every node — no Patroni, no standbys",
                           self.step_start_servers)

            self._step("Create Spock extensions",
                       "spock and dblink on every Spock node",
                       self.step_spock_extensions)

            self._step("Load zodan procedures",
                       "the cross-wiring library used by spock.add_node",
                       self.step_load_zodan)

            self._step("Cross-wire Spock nodes",
                       "spock.add_node joins each node to every peer, both ways",
                       self.step_crosswire)

            # Only now. zodan's prerequisite check refuses to cross-wire a
            # node whose database already carries lolor — it rejects the lolor
            # schema outright, and in fact any user table at all on the joining
            # node. So the extensions are installed on the hosts before this
            # and created in the databases after it.
            if self._in_database_extensions():
                self._step(
                    "Create optional extensions",
                    "node identity GUCs, then CREATE EXTENSION on every node",
                    self.step_create_pg_extensions)

            if any(item["name"] in pg_extensions.REPLICATED_TABLES
                   for item in self.plan.pg_extensions):
                self._step(
                    "Replicate extension tables",
                    "lolor's large-object tables join the default repset",
                    self.step_replicate_extension_tables,
                    required=False)

            self._step("Enable DDL replication",
                       "schema changes propagate automatically",
                       self.step_ddl_replication,
                       required=False)

            if not self.skip_verify:
                self._step("Verify replication",
                           "node visibility and subscription state on every node",
                           self.step_verify)

            self._step("Collect health snapshot",
                       "seeds the dashboard and the report",
                       self.step_snapshot, required=False)

        except DeploymentFailed as exc:
            outcome = "failed"
            failure = str(exc)
            self.log.info("")
            self.log.error(f"Deployment failed — {failure}")
        except Exception as exc:  # pragma: no cover - unexpected failure path
            outcome = "failed"
            failure = f"unexpected error: {exc}"
            self.log.error(failure)
            self.log.debug(traceback.format_exc())

        duration = round(time.time() - started, 1)
        counts = self.log.counts()

        # Save state even on failure: a half-built cluster still needs to be
        # inspectable and cleanable.
        try:
            state_file = state.save(
                self.plan,
                extra={
                    "run_id": self.log.run_id,
                    "outcome": outcome,
                    "duration": duration,
                    "log_dir": str(self.log.root),
                    "warnings": self.warnings,
                },
            )
        except Exception as exc:
            state_file = None
            self.warnings.append(f"could not save cluster state: {exc}")

        result = {
            "run_id": self.log.run_id,
            "cluster": self.plan.cluster_name,
            "outcome": outcome,
            "failure": failure,
            "duration": duration,
            "steps": self.log.steps,
            "counts": counts,
            "warnings": self.warnings,
            "results": self.results,
            "plan": self.plan,
            "log_dir": str(self.log.root),
            "state_file": str(state_file) if state_file else None,
        }

        self._print_summary(result)
        return result

    def _print_summary(self, result):
        self.log.banner(f"Deployment {result['outcome']} in {result['duration']}s")
        for line in setup_report.lines(result):
            self.log.info(line)
        self.log.info("")
        counts = result["counts"]
        self.log.info(
            f"Steps: {counts.get('passed', 0)} passed, "
            f"{counts.get('failed', 0)} failed, "
            f"{counts.get('skipped', 0)} skipped"
        )

        if result["outcome"] == "succeeded":
            self.log.info("")
            self.log.info("Connect to any node without a password:")
            for node in self.plan.spock_nodes:
                self.log.info(
                    f"  psql -h {node.address} -p {node.pg_port} "
                    f"-U {self.plan.db_user} -d {self.plan.db_name}"
                    f"    # or: psql service={node.name}"
                )

        if result["warnings"]:
            self.log.info("")
            self.log.info(f"Warnings ({len(result['warnings'])}):")
            for warning in result["warnings"]:
                self.log.info(f"  - {warning}")

        self.log.info("")
        self.log.info(f"Logs: {result['log_dir']}")


# ---------------------------------------------------------------------------
# Entry point used by the shell wrapper
# ---------------------------------------------------------------------------


def deploy(options, confirm=None):
    """Build a plan from resolved options and deploy it.

    `options` is the dict pg_deploy_cluster.sh's Python side assembles from
    flags and interactive answers. `confirm` is called with the plan once the
    summary has been printed; returning False stops before anything is touched.
    """
    hosts, defaults = inventory.load(options.get("inventory"))

    for warning in inventory.check_key_permissions(hosts):
        print(f"WARN  {warning}")

    run_id = new_run_id(options.get("cluster_name") or "cluster")
    run_logger = RunLogger(run_id)

    pins = inventory.expected_versions(
        options.get("pg_major") or defaults.get("pg_major", "17"),
        options.get("spock_major") or defaults.get("spock_major", "50"),
    )

    plan, warnings = topology.plan_cluster(
        hosts=hosts,
        cluster_name=options.get("cluster_name") or defaults.get("cluster_name", "pgedge"),
        node_count=int(options.get("node_count") or defaults.get("node_count", 2)),
        standby_of=options.get("standby_of") or defaults.get("standby_of", []),
        db_name=options.get("db_name") or defaults.get("db_name", "postgres"),
        db_user=options.get("db_user") or defaults.get("db_user", "postgres"),
        db_password=options.get("db_password") or defaults.get("db_password", "postgres"),
        pg_major=options.get("pg_major") or defaults.get("pg_major", "17"),
        pg_version=options.get("pg_version") or pins.get("pg_version", ""),
        spock_major=options.get("spock_major") or defaults.get("spock_major", "50"),
        repo_channel=options.get("repo_channel") or defaults.get("repo_channel", "release"),
        deploy_mode=options.get("deploy_mode") or "packages",
        base_pg_port=int(options.get("base_port") or defaults.get("base_port", 5432)),
        base_restapi_port=int(
            options.get("base_restapi_port") or defaults.get("base_restapi_port", 8008)
        ),
        data_root=options.get("data_root") or defaults.get("data_root", topology.DEFAULT_DATA_ROOT),
        extra_hba_cidrs=options.get("hba_cidrs") or defaults.get("hba_cidrs", []),
        source_build=options.get("source_build") or defaults.get("source_build", {}),
        zodan_sql=options.get("zodan_sql") or pins.get("zodan_sql", ""),
        pg_extensions=options.get("pg_extensions") or [],
        synchronous_mode=options.get("synchronous_mode")
        or defaults.get("synchronous_mode", "off"),
        synchronous_node_count=int(
            options.get("synchronous_node_count")
            or defaults.get("synchronous_node_count", 1)
        ),
        synchronous_mode_strict=bool(
            options.get("synchronous_mode_strict")
            if options.get("synchronous_mode_strict") is not None
            else defaults.get("synchronous_mode_strict", False)
        ),
        edge_sync=options.get("edge_sync") or defaults.get("edge_sync", "off"),
        edge_sync_count=int(
            options.get("edge_sync_count")
            or defaults.get("edge_sync_count", 1)
        ),
        ha=options.get("ha") or defaults.get("ha", "patroni"),
        run_id=run_id,
    )

    for warning in warnings:
        run_logger.warn(warning)

    deployer = ClusterDeployer(
        plan,
        run_logger=run_logger,
        clean=bool(options.get("clean")),
        skip_verify=bool(options.get("skip_verify")),
        confirm=confirm,
    )
    deployer.warnings.extend(warnings)

    try:
        return deployer.run()
    finally:
        deployer.close()
