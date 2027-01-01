#!/usr/bin/env python3
"""Add a new Spock node to a running cluster.

This is `cluster add-node` — a new multi-master peer, not a physical standby
(that is add_standby.py). The new node ends up cross-wired to every existing
node in both directions and carrying a copy of their data.

How the data gets there differs from the pgEdge CLI, deliberately. The CLI
restored the new node from a pgBackRest physical backup of a source node and
then promoted it. Here, zodan's Phase 5 creates the source-to-new subscription
with synchronize_structure and synchronize_data both true, so Spock copies the
schema and rows logically. That needs no backup infrastructure and no
pgBackRest stanza, at the cost of being slower than a physical restore on a
large dataset — a reasonable trade for a tool whose whole premise is native
packages and no side channels.

Two steps here are easy to overlook and both break the join if skipped:

  * every existing node's pg_hba must learn the new node's address, or the
    new node's replication connections are refused
  * every existing node's .pgpass must learn it too, or zodan's dblink calls
    from the new node back to its peers cannot authenticate
"""

import time

from aspects import (
    auth_setup,
    configure_repository,
    health,
    inventory,
    package_management,
    patroni_management,
    pg_instance,
    pg_extensions,
    pg_server_management,
    platform_detect,
    prereq_setup,
    source_build,
    spock_management,
    state,
)
from aspects.cluster_model import Host, Node, ROLE_SPOCK
from aspects.logging_setup import RunLogger, new_run_id
from aspects.ssh_executor import build_executor
from deployment import topology


class AddNodeError(RuntimeError):
    pass


def _executor_for(plan, host_name, cache, run_logger):
    if host_name not in cache:
        host = plan.host(host_name)
        executor = build_executor(
            {
                "name": host.name,
                "host": host.address,
                "username": host.username,
                "key_file": host.key_file,
                "port": host.port,
                "local": host.local,
            },
            run_logger=run_logger,
        )
        executor.connect()
        cache[host_name] = executor
    return cache[host_name]


def next_node_name(plan):
    """The next nN not already taken."""
    used = {n.name for n in plan.nodes}
    index = 1
    while f"n{index}" in used:
        index += 1
    return f"n{index}"


def resolve_host(plan, host_name, inventory_path=None):
    """Pick the host for the new node, pulling it from the inventory if needed.

    Returns (host, added_to_plan, note).
    """
    if host_name:
        for host in plan.hosts:
            if host.name == host_name:
                return host, False, None

        # Not in the cluster yet — look it up in the inventory so a cluster can
        # grow onto a machine that was not part of the original deployment.
        hosts, _ = inventory.load(inventory_path)
        for candidate in hosts:
            if candidate.name == host_name:
                return candidate, True, (
                    f"{host_name} is not part of this cluster yet; it will be "
                    f"prepared from scratch"
                )
        raise AddNodeError(
            f"host {host_name!r} is neither in the cluster nor in the "
            f"inventory. Cluster hosts: "
            f"{', '.join(h.name for h in plan.hosts)}"
        )

    # No host given: prefer one with no Spock node, else the least loaded.
    without_spock = [
        h for h in plan.hosts
        if not any(n.is_spock for n in plan.nodes_on(h.name))
    ]
    if without_spock:
        return without_spock[0], False, None

    target = min(plan.hosts, key=lambda h: len(plan.nodes_on(h.name)))
    return target, False, (
        f"every host already carries a Spock node, so {target.name} takes a "
        f"second one on a separate port — it shares a failure domain with the "
        f"node already there"
    )


def next_ports(plan, host_name):
    used_pg = {n.pg_port for n in plan.nodes_on(host_name)}
    used_api = {n.restapi_port for n in plan.nodes_on(host_name)}
    pg_port = plan.base_pg_port
    while pg_port in used_pg:
        pg_port += 1
    api_port = plan.base_restapi_port
    while api_port in used_api:
        api_port += 1
    return pg_port, api_port


def bin_dir_for(plan, host, pg_major):
    """Where a given major's binaries live on this host.

    Per major, always: a cluster's existing server is at its own path, and a
    node asked to run a different major must be looked for — and installed —
    somewhere else entirely.
    """
    if plan.deploy_mode == "source":
        return source_build.bin_dir(pg_major)
    return platform_detect.pg_bin_dir(host.family, pg_major)


def cluster_version(plan):
    """The PostgreSQL version a new node has to match or beat."""
    return plan.pg_version or plan.pg_major


def check_version(plan, requested):
    """Reject a new node older than the cluster it is joining.

    Spock replicates logically, so a newer node reading an older node's stream
    is fine — the other direction is not: an older server cannot replay what a
    newer one produces, and its catalogs may lack what the newer peers expect.
    Returns the version to install, or raises.
    """
    minimum = cluster_version(plan)
    if not requested:
        return minimum
    if not pg_server_management.is_at_least(requested, minimum):
        raise AddNodeError(
            f"PostgreSQL {requested} is older than the cluster's {minimum}. "
            f"A new node must run the same version or newer — pass "
            f"--pg-version {minimum} or later."
        )
    return requested


SPOCK_MAJORS = ("50", "60")


def check_spock(plan, requested):
    """Resolve the Spock major for a new node. Returns (major, warnings).

    A newer Spock on the new node is supported and is how a cluster migrates
    majors: zodan on `main` allows it explicitly —

        the new node must run the same or a newer major.minor than every
        existing node (for example a 6.0.x node joining a cluster of 5.0.x
        nodes, or of 5.0.x and 6.0.x nodes)

    — because the new node's sync worker knows how to talk to older providers,
    not the other way around. An *older* Spock is refused for that same
    reason, here rather than after a half-hour build.

    The direction only holds with the newer zodan: the v5_STABLE script
    requires major.minor to match exactly, so a mixed add loads zodan from the
    new node's own branch (see spock_management.stage_zodan).
    """
    major = str(requested or plan.spock_major)
    if major not in SPOCK_MAJORS:
        raise AddNodeError(
            f"Spock major must be one of {', '.join(SPOCK_MAJORS)}, not "
            f"{major!r}"
        )
    if int(major) < int(plan.spock_major):
        raise AddNodeError(
            f"this cluster runs spock{plan.spock_major}, and a new node may "
            f"not run an older Spock than its peers — its sync worker would "
            f"have to read a stream from a newer provider. Add the node with "
            f"--spock-major {plan.spock_major} or later."
        )
    notes = []
    if major != str(plan.spock_major):
        notes.append(
            f"mixed-version add: {plan.spock_major} -> {major}. spock.add_node "
            f"allows a newer node to join older peers, and every node must "
            f"already run Spock 5.0.9 or later for that check to pass. Until "
            f"the other nodes are upgraded the cluster is mixed — that is a "
            f"migration in progress, not a resting state."
        )
    return major, notes


def add(cluster_name, host_name=None, node_name=None, source_node=None,
        inventory_path=None, db_password=None, run_logger=None,
        skip_verify=False, pg_version="", spock_major="", spock_branch=""):
    """Add one Spock node. Returns a result dict; never raises."""

    log = run_logger or RunLogger(new_run_id(f"{cluster_name}-add-node"))
    executors = {}
    started = time.time()
    warnings = []
    # Set once the node is registered in the plan: a failure after that point
    # leaves it inspectable and removable, and whoever retries has to know.
    registered = ""

    try:
        # Inside the try: a cluster with no saved state is an ordinary
        # refusal with a message, not a traceback out of a function that
        # promises to return a result dict.
        plan, metadata = state.load(cluster_name, db_password=db_password)
        plan.db_password = state.resolve_password(plan, explicit=db_password)

        if not plan.spock_nodes:
            raise AddNodeError(
                f"cluster {cluster_name!r} has no Spock nodes to join"
            )

        source = plan.node(source_node) if source_node else plan.spock_nodes[0]
        if not source.is_spock:
            raise AddNodeError(
                f"{source.name} is a standby and cannot be a join source; pick "
                f"one of {', '.join(n.name for n in plan.spock_nodes)}"
            )

        target_host, host_is_new, note = resolve_host(plan, host_name,
                                                      inventory_path)
        if note:
            warnings.append(note)
            log.warn(note)

        name = node_name or next_node_name(plan)
        if name in {n.name for n in plan.nodes}:
            raise AddNodeError(f"node {name!r} already exists in this cluster")

        # Checked before a single package is installed: an older version is a
        # dead end, and finding that out after a 20-minute prepare is no help.
        wanted_version = check_version(plan, pg_version)
        wanted_major = pg_server_management.major_of(wanted_version) or plan.pg_major
        wanted_spock, spock_notes = check_spock(plan, spock_major)
        for note in spock_notes:
            warnings.append(note)
            log.warn(note)
        # The cluster's recorded branch belongs to the cluster's Spock major;
        # a node on the other major needs that major's branch instead.
        if spock_branch:
            wanted_branch = spock_branch
        elif wanted_spock == str(plan.spock_major):
            wanted_branch = ((plan.source_build or {}).get("spock_branch")
                             or source_build.default_spock_branch(wanted_spock))
        else:
            wanted_branch = source_build.default_spock_branch(wanted_spock)
        if spock_branch and plan.deploy_mode != "source":
            note = (
                f"--spock-branch {spock_branch} only applies to a source build; "
                f"this cluster installs packages, so spock{wanted_spock} comes "
                f"from the {plan.repo_channel} channel"
            )
            warnings.append(note)
            log.warn(note)
        if wanted_major != plan.pg_major:
            warnings.append(
                f"{name} will run PostgreSQL {wanted_major} while the rest of "
                f"the cluster runs {plan.pg_major}; Spock replicates logically "
                f"across majors, but keep the mixed state short-lived"
            )

        if host_is_new:
            plan.hosts.append(target_host)

        pg_port, api_port = next_ports(plan, target_host.name)

        node = Node(
            name=name,
            role=ROLE_SPOCK,
            host=target_host.name,
            address=target_host.address,
            pg_port=pg_port,
            restapi_port=api_port,
            data_dir=f"{plan.data_root}/{name}",
            # A new Spock node is the leader of its own new scope.
            scope=f"{plan.cluster_name}-{name}",
            config_file=(f"/etc/patroni/{name}.yml" if plan.uses_patroni
                         else f"{plan.data_root}/{name}/postgresql.conf"),
            pgpass_file=f"{plan.data_root}/pgpass_{name}",
            spock_major=wanted_spock,
        )

        log.banner(f"Adding Spock node {name} to cluster '{cluster_name}'")
        log.info(f"    host      : {target_host.name} ({target_host.address})")
        log.info(f"    version   : PostgreSQL {wanted_version} "
                 f"(cluster runs {cluster_version(plan)})")
        log.info(f"    spock     : spock{wanted_spock}"
                 + (f" from branch {wanted_branch}"
                    if plan.deploy_mode == "source" else
                    f" (cluster runs spock{plan.spock_major})"))
        log.info(f"    postgres  : {node.address}:{node.pg_port}")
        if plan.uses_patroni:
            log.info(f"    patroni   : {node.address}:{node.restapi_port}")
            log.info(f"    scope     : {node.scope}")
        else:
            log.info("    patroni   : none — started with pg_ctl")
        log.info(f"    joining   : via {source.name} "
                 f"({len(plan.spock_nodes)} existing node(s))")
        log.info("")

        existing_nodes = list(plan.nodes)
        # Register before generating any config: pg_hba and .pgpass are built
        # from plan.nodes, and every node must know about the newcomer.
        plan.nodes.append(node)
        registered = name

        # --- 1. prepare the host ---------------------------------------
        log.step_start("Prepare host",
                       f"platform, packages and paths on {target_host.name}")
        executor = _executor_for(plan, target_host.name, executors, log)
        info = platform_detect.detect(executor)
        topology.apply_platform(
            plan, target_host, info,
            advertise_address=platform_detect.advertise_for(
                executor, target_host.address
            ),
        )
        node.family = target_host.family
        # Probe the major that was asked for, not the cluster's. A host already
        # carrying a node has that major installed, and looking there would
        # find it, report "already installed" and quietly ignore the version
        # the caller chose.
        node.bin_dir = bin_dir_for(plan, target_host, wanted_major)

        installed_version = pg_server_management.server_version(
            executor, node.bin_dir, node=node.name
        )
        if installed_version:
            if not pg_server_management.is_at_least(installed_version,
                                                    cluster_version(plan)):
                log.step_end("failed",
                             f"PostgreSQL {installed_version} is too old")
                raise AddNodeError(
                    f"{target_host.name} already has PostgreSQL "
                    f"{installed_version}, older than the cluster's "
                    f"{cluster_version(plan)}. Upgrade that host, or add the "
                    f"node on a machine running {cluster_version(plan)} or newer."
                )
            node.pg_version = installed_version

            # The server is already here, so the install path that would have
            # honoured a Spock choice never runs. Doing it now means touching
            # spock.so inside a prefix — which is shared by every node built
            # against it, so it is only safe while no node uses this one.
            #
            # "Asked for" has to mean *different from what is installed*. A
            # branch that merely repeats the cluster's own is what these
            # binaries were already built from: rebuilding it would change
            # nothing and refusing it would block a perfectly ordinary add.
            cluster_branch = ((plan.source_build or {}).get("spock_branch")
                              or source_build.default_spock_branch(plan.spock_major))
            spock_asked_for = (
                wanted_spock != str(plan.spock_major)
                or (bool(spock_branch) and spock_branch != cluster_branch)
            )
            # A prefix that already exists can carry a Spock of a different
            # major than the one asked for — a leftover from an earlier build of
            # a different branch into the same prefix. The branch/major request
            # above matches the cluster, so it never flags this; the installed
            # extension's own version does. Without it the stale binary is
            # reused silently (a node labelled spock60 actually running 5.1.0).
            # Only worth probing when the request matched the cluster: if Spock
            # was already asked for, it is rebuilt regardless.
            installed_spock = ""
            spock_major_mismatch = False
            if not spock_asked_for:
                installed_spock = source_build.installed_spock_version(
                    executor, node.bin_dir, node=node.name)
                spock_major_mismatch = bool(installed_spock) and (
                    source_build.spock_major_label(installed_spock)
                    != wanted_spock)
                if spock_major_mismatch:
                    log.info(
                        f"    {node.bin_dir} carries spock {installed_spock} "
                        f"(spock{source_build.spock_major_label(installed_spock)}"
                        f"), not the spock{wanted_spock} asked for — it will be "
                        f"rebuilt from {wanted_branch}")
            needs_spock = spock_asked_for or spock_major_mismatch
            sharers = [n.name for n in existing_nodes if n.bin_dir == node.bin_dir]
            if needs_spock and sharers:
                # Name the difference that triggered this, and the two ways
                # out. "Use the cluster's spock50" reads as nonsense to someone
                # who did choose spock50 and changed only the branch.
                if spock_major_mismatch:
                    changed = f"spock{wanted_spock}"
                    current = (f"the installed spock"
                               f"{source_build.spock_major_label(installed_spock)}")
                elif wanted_spock != str(plan.spock_major):
                    changed = f"spock{wanted_spock}"
                    current = f"the cluster's spock{plan.spock_major}"
                else:
                    changed = f"branch {wanted_branch}"
                    current = f"the cluster's branch {cluster_branch}"
                log.step_end("failed", "Spock is shared with running nodes")
                raise AddNodeError(
                    f"{', '.join(sharers)} run from {node.bin_dir}, and Spock "
                    f"lives inside that prefix: building {changed} there would "
                    f"replace the Spock those nodes are running, while they "
                    f"are running it.\n"
                    f"  Either add {name} with {current} — it "
                    f"then reuses what is already built — or give it a prefix "
                    f"of its own with a different PostgreSQL version "
                    f"(--pg-version), which is what makes a different Spock "
                    f"safe to build."
                )
            if needs_spock and plan.deploy_mode == "source":
                source_build.rebuild_spock(
                    executor, target_host, plan, wanted_major, wanted_branch,
                    run_logger=log,
                )
            elif needs_spock:
                package_management.install(
                    executor, target_host.family,
                    platform_detect.server_packages(
                        target_host.family, wanted_major, wanted_spock
                    ),
                    node=node.name,
                )
                log.info(f"    installed spock{wanted_spock} for "
                         f"PostgreSQL {wanted_major}")

            if "." in str(wanted_version) and installed_version != wanted_version:
                warnings.append(
                    f"{target_host.name} already has PostgreSQL "
                    f"{installed_version} at {node.bin_dir}; {name} uses that "
                    f"rather than the {wanted_version} requested"
                )
            log.step_end("passed",
                         f"{info['pretty']} — PostgreSQL {installed_version} "
                         f"already installed at {node.bin_dir}")
        else:
            if plan.deploy_mode == "source":
                # A source cluster builds what it needs. The requested major is
                # compiled into its own prefix, alongside whatever is already
                # installed — refusing would leave the node unbuildable, since
                # no repository supplies this cluster's servers.
                if not pg_server_management.is_exact_version(wanted_version):
                    log.step_end("failed", "no exact version to build")
                    raise AddNodeError(
                        f"This cluster is built from source, so {name} needs an "
                        f"exact PostgreSQL version to compile — {wanted_major}.1, "
                        f"or {wanted_major}beta3 for a major with no release "
                        f"yet — not {wanted_version!r}."
                    )
                log.info(f"    building PostgreSQL {wanted_version} from source "
                         f"— this takes 20-40 minutes")
                build = source_build.build_major(
                    executor, target_host, plan, wanted_version,
                    spock_branch=wanted_branch, run_logger=log,
                )
                node.bin_dir = source_build.bin_dir(wanted_major)
                node.pg_version = pg_server_management.server_version(
                    executor, node.bin_dir, node=node.name
                )
                if not node.pg_version:
                    log.step_end("failed", "built PostgreSQL is not runnable")
                    raise AddNodeError(
                        f"{target_host.name}: no runnable server at "
                        f"{node.bin_dir} after building {wanted_version}"
                    )
                if wanted_major != plan.pg_major:
                    warnings.append(
                        f"{name} runs a separately built PostgreSQL "
                        f"{node.pg_version} at {build['prefix']}; the rest of "
                        f"the cluster stays on {plan.pg_major}"
                    )
                log.step_end("passed",
                             f"{info['pretty']} — PostgreSQL {node.pg_version} "
                             f"built at {node.bin_dir}")
            else:
                prereq_setup.install_prerequisites(executor, node=node.name)
                configure_repository.configure(
                    executor, target_host.family, plan.repo_channel, node=node.name
                )
                packages = platform_detect.server_packages(
                    target_host.family, wanted_major, wanted_spock
                )
                if plan.uses_patroni:
                    packages += platform_detect.patroni_packages(
                        target_host.family)
                log.info(f"    installing {', '.join(packages)}")
                package_management.install(
                    executor, target_host.family, packages, node=node.name
                )
                node.pg_version = pg_server_management.server_version(
                    executor, node.bin_dir, node=node.name
                )
                if node.pg_version and not pg_server_management.is_at_least(
                    node.pg_version, cluster_version(plan)
                ):
                    log.step_end("failed",
                                 f"installed PostgreSQL {node.pg_version} is too old")
                    raise AddNodeError(
                        f"{target_host.name} installed PostgreSQL "
                        f"{node.pg_version}, older than the cluster's "
                        f"{cluster_version(plan)}. The repository channel may "
                        f"not carry {wanted_version} for this platform."
                    )
                if not node.pg_version:
                    log.step_end("failed", "PostgreSQL not runnable after install")
                    raise AddNodeError(
                        f"{target_host.name}: no PostgreSQL server at "
                        f"{node.bin_dir} after installing {', '.join(packages)}"
                    )
                if "." in str(wanted_version) and node.pg_version != wanted_version:
                    warnings.append(
                        f"asked for PostgreSQL {wanted_version}, but the "
                        f"{plan.repo_channel} channel carries {node.pg_version} — "
                        f"{name} runs {node.pg_version}"
                    )
                log.step_end("passed",
                             f"{info['pretty']} — PostgreSQL {node.pg_version} "
                             f"installed at {node.bin_dir}")

        # --- 1a. what the providers actually run ----------------------
        # The plan says what was asked for; the source node says what is there,
        # and a joining node has to be able to replay whatever that is. lolor
        # is the case that bites: zodan's structure sync emits CREATE EXTENSION
        # lolor on the new node, and that fails unless the library is already
        # in shared_preload_libraries — which is set at startup, so it has to
        # be decided before the node is configured, not after it has joined.
        source_executor = _executor_for(plan, source.host, executors, log)
        present = pg_extensions.installed_on(source_executor, plan, source)
        for found in present:
            if any(item["name"] == found for item in plan.pg_extensions):
                continue
            plan.pg_extensions.append(pg_extensions.selection_for(found))
            warnings.append(
                f"{source.name} has {found} installed but the saved cluster "
                f"state did not record it; {name} is being given it too"
            )
            log.warn(warnings[-1])

        preload = pg_extensions.preload_libraries(plan.pg_extensions)
        if preload:
            log.info(f"    {name} will preload {', '.join(preload)} "
                     f"(required before it can replay {source.name}'s schema)")

        # --- 1b. the cluster's optional extensions --------------------
        # A node joining a cluster that uses lolor or snowflake has to have
        # them too, from the same source and ref: zodan synchronises the schema
        # these extensions create, and a node missing the extension cannot
        # apply it.
        selections = pg_extensions.selections_of(plan)
        if selections:
            log.step_start(
                "Install the cluster's optional extensions",
                ", ".join(f"pgedge-{item['name']}" for item in selections),
            )
            pg_extensions.validate(selections, node.pg_version or wanted_major)
            pg_extensions.install_packages(
                executor, target_host.family, selections, wanted_major,
                node=node.name, run_logger=log,
            )
            # Build against the new node's own prefix and major, not the
            # cluster's: a node on a different PostgreSQL major (a pg18 node
            # joining a pg16 cluster) needs these extensions in its own pg18,
            # or the joining structure sync's CREATE EXTENSION has nothing to
            # create and the join fails.
            pg_extensions.build_on_host(executor, plan, target_host, selections,
                                        run_logger=log, bin_dir=node.bin_dir,
                                        pg_major=wanted_major)
            log.step_end("passed",
                         ", ".join(pg_extensions.unparse([item])
                                   for item in selections))

        # --- 2. auth everywhere ---------------------------------------
        log.step_start("Refresh passwordless psql",
                       "teach every host about the new node")
        for host in plan.hosts:
            host_executor = _executor_for(plan, host.name, executors, log)
            if not host.bin_dir:
                topology.apply_platform(
                    plan, host, platform_detect.detect(host_executor),
                    advertise_address=platform_detect.advertise_for(
                        host_executor, host.address
                    ),
                )
            auth_setup.configure_host(
                host_executor, host.family, plan.nodes, plan.db_user,
                plan.db_password, plan.db_name, host.bin_dir, node=host.name,
            )
        log.step_end("passed", f"{len(plan.hosts)} host(s) updated")

        # --- 3. widen pg_hba on the existing nodes --------------------
        log.step_start(
            "Authorise the new node on its peers",
            "rewrite pg_hba on every existing node and reload "
            + ("Patroni" if plan.uses_patroni else "it"),
        )
        reloaded, hba_problems, dormant = [], [], []
        for existing in existing_nodes:
            existing_executor = _executor_for(plan, existing.host, executors, log)
            if not plan.uses_patroni:
                pg_instance.write_hba(existing_executor, plan, existing)
                ok, output = pg_instance.reload(existing_executor, plan, existing)
                if ok:
                    reloaded.append(existing.name)
                else:
                    hba_problems.append(f"{existing.name}: {output[:200]}")
                continue
            # Regenerating from the plan (which now includes the new node)
            # widens pg_hba; Patroni rewrites pg_hba.conf on reload.
            patroni_management.write_config(existing_executor, plan, existing,
                                            run_logger=log)
            binary = patroni_management.patronictl_binary(
                existing_executor, node=existing.name
            )
            ok, output = existing_executor.try_run(
                f"{binary} -c {existing.config_file} reload {existing.scope} "
                f"{existing.name} --force",
                node=existing.name,
            )
            if ok:
                reloaded.append(existing.name)
                continue

            # A node that never finished being built — a previous add that
            # failed leaves one registered, its scope uninitialised — cannot be
            # reloaded, and does not need to be: it is serving nobody, and the
            # config just written is what it will read when it does start.
            # Only a *running* node that refuses to reload is fatal, because
            # that one really will turn the newcomer away.
            members = patroni_management.list_members(
                existing_executor, existing, node_name=existing.name
            )
            if not any(member.get("name") == existing.name for member in members):
                dormant.append(existing.name)
                warnings.append(
                    f"{existing.name} is registered but not running (its scope "
                    f"{existing.scope} is uninitialised), so it could not be "
                    f"reloaded. Its configuration now includes {name} and will "
                    f"apply when it starts. Remove it if it is a leftover: "
                    f"./pg_cluster_ctl.sh node remove {existing.name} --wipe-data"
                )
                continue

            hba_problems.append(f"{existing.name}: {output.strip()[:200]}")

        if hba_problems:
            log.step_end("failed", "; ".join(hba_problems))
            raise AddNodeError(
                "could not reload "
                + ("Patroni" if plan.uses_patroni else "PostgreSQL")
                + " on every running node, so the new node's replication "
                "connections would be refused:\n  "
                + "\n  ".join(hba_problems)
            )
        log.step_end(
            "passed",
            f"reloaded {', '.join(reloaded) or 'nothing'}"
            + (f"; skipped {', '.join(dormant)} (not running)" if dormant else "")
        )

        # --- 4. bring the new node up ---------------------------------
        if not plan.uses_patroni:
            log.step_start("Start the new node", "initdb and pg_ctl")
            pg_instance.initialise(executor, plan, node, run_logger=log)
            log.info(f"    {pg_instance.start(executor, plan, node, run_logger=log)}")
            ok, detail = pg_instance.wait_for_primary(executor, plan, node)
            if not ok:
                logs = pg_instance.logs(executor, plan, node, lines=40)
                log.step_end("failed", detail)
                raise AddNodeError(f"{name} did not come up: {detail}\n{logs}")
            log.step_end("passed", detail)
        else:
            log.step_start("Bootstrap the new node with Patroni",
                           f"scope {node.scope}")
            patroni_management.write_config(executor, plan, node, run_logger=log)
            unit = patroni_management.write_service_unit(executor, plan, node)
            log.info(f"    {node.config_file}, {unit}")
            message = patroni_management.start(executor, plan, node,
                                               run_logger=log)
            log.info(f"    {message}")
            ok, role, detail = patroni_management.wait_for_role(
                executor, node, ["Leader", "Master", "Primary"], timeout=420,
                run_logger=log,
            )
            if not ok:
                logs = patroni_management.logs(executor, node.name)
                log.step_end("failed", f"never became leader ({detail})")
                raise AddNodeError(
                    f"{name} did not bootstrap as leader of {node.scope}: "
                    f"{detail}\n{logs}"
                )
            log.step_end("passed", f"{role} of {node.scope}")

        # --- 5. spock on the new node ---------------------------------
        log.step_start("Prepare Spock on the new node",
                       "extensions and the zodan procedures")
        pg_server_management.wait_for_ready(
            executor, node.bin_dir, node.pg_port, plan.db_user, timeout=120,
            node=node.name,
        )
        spock_management.create_extensions(executor, plan, node, run_logger=log)
        # The branch this node's Spock came from, so zodan matches the
        # extension rather than just its major.
        script = spock_management.load_zodan(executor, plan, node,
                                             run_logger=log,
                                             branch=wanted_branch)
        version = spock_management.spock_version(executor, plan, node)
        log.step_end("passed", f"spock {version or 'unknown'}, {script} loaded")

        # --- 5b. what the join itself requires ------------------------
        # Checked here rather than discovered inside zodan: a failure during
        # add_node leaves the node half-registered, while a failure now leaves
        # it merely started.
        if preload:
            log.step_start("Check the preloaded libraries",
                           ", ".join(preload) + f" on {name}")
            loaded = pg_extensions.preloaded_libraries(executor, plan, node)
            missing = [library for library in preload if library not in loaded]
            if missing:
                log.step_end("failed", f"{', '.join(missing)} not loaded")
                raise AddNodeError(
                    f"{name} does not preload {', '.join(missing)}, and "
                    f"{source.name} has it installed. Joining would fail when "
                    f"zodan replays {source.name}'s schema, leaving {name} "
                    f"half-registered. shared_preload_libraries on {name} is "
                    f"currently '{', '.join(loaded) or 'empty'}'."
                )
            log.step_end("passed", f"{', '.join(loaded)}")

        # zodan refuses to join a node that lacks an extension whose tables the
        # source replicates -- "Please run CREATE EXTENSION lolor on the new
        # node first". It is satisfied by the extension being present and its
        # tables empty, which is what a node that has just bootstrapped has.
        # Everything else is still created after the join, where the structure
        # sync has had its say.
        prejoin = pg_extensions.required_before_join(
            source_executor, plan, source, executor, node, selections=selections)
        if prejoin:
            names = ", ".join(item["name"] for item in prejoin)
            log.step_start("Create what the join requires",
                           f"{names} on {name}, because {source.name} "
                           f"replicates its tables")
            pg_extensions.create_on_node(executor, plan, node,
                                         selections=prejoin, run_logger=log)
            log.step_end("passed", f"{names} created before joining")

        # --- 6. cross-wire --------------------------------------------
        log.step_start(
            "Cross-wire into the cluster",
            f"spock.add_node via {source.name}; the source-to-new subscription "
            f"copies schema and data",
        )
        joined, output = spock_management.add_node(
            executor, plan, source, node, run_logger=log
        )
        log.node(node.name, output)

        if joined is None:
            # Not a verdict: zodan's tally is a snapshot, and the reverse
            # subscription is usually still initializing when it is taken.
            if spock_management.settled(output):
                log.info("    zodan reported no errors — waiting for the "
                         "subscriptions to start replicating")
                joined, detail = spock_management.wait_for_subscriptions(
                    lambda target: _executor_for(plan, target.host, executors, log),
                    plan, [source, node], run_logger=log,
                )
                if not joined:
                    log.step_end("failed", detail)
                    raise AddNodeError(
                        f"{name} joined but its subscriptions never started "
                        f"replicating: {detail}. Full zodan output is in "
                        f"{log.node_log_path(name)}"
                    )
            else:
                joined = False

        if not joined:
            rate = spock_management.parse_success_rate(output)
            log.step_end("failed", f"zodan success rate {rate}%"
                         if rate is not None else "zodan reported failure")
            raise AddNodeError(
                f"cross-wiring {name} via {source.name} failed"
                + (f" (zodan success rate {rate}%)" if rate is not None else "")
                + f". {name} is registered but only partially wired — full "
                  f"zodan output is in {log.node_log_path(name)}"
            )
        peers = ", ".join(n.name for n in plan.spock_nodes)
        log.step_end("passed", f"cluster is now a full mesh of {peers}")

        # --- 6b. the cluster's optional extensions --------------------
        # Only now: zodan refuses to join a node whose database already carries
        # lolor, so the extension is installed on the host before the join and
        # created in the database after it. The identity GUC has to be distinct
        # from every existing node's, which is what node_id gives a node that
        # was not in plan.spock_nodes when the cluster was first numbered.
        if selections:
            log.step_start("Create the cluster's optional extensions",
                           ", ".join(f"pgedge-{item['name']}"
                                     for item in selections))
            created = pg_extensions.create_on_node(
                executor, plan, node, selections=selections, run_logger=log,
                strict=False,
            )
            pg_extensions.replicate_tables(executor, plan, node,
                                           selections=selections,
                                           run_logger=log)
            log.step_end("passed", ", ".join(created) or "nothing to create")

        # --- 7. DDL replication ---------------------------------------
        log.step_start("Enable DDL replication", "on the new node")
        spock_management.enable_ddl_replication(executor, plan, node,
                                                run_logger=log)
        log.step_end("passed", "schema changes will propagate automatically")

        # --- 8. verify ------------------------------------------------
        if not skip_verify:
            log.step_start("Verify replication",
                           "every node sees every peer, all subscriptions live")

            def executor_for(target):
                return _executor_for(plan, target.host, executors, log)

            ok, findings = spock_management.verify_replication(
                executor_for, plan, run_logger=log
            )
            if ok:
                log.step_end("passed",
                             f"all {len(plan.spock_nodes)} nodes replicating")
            else:
                log.step_end("failed", "; ".join(findings["problems"]))
                warnings.extend(findings["problems"])
                log.warn(
                    "the node joined but replication is not fully converged; "
                    "it may still be completing its initial data sync"
                )

        snapshot = health.snapshot(plan, run_logger=log)
        state.save(plan, extra={
            **metadata,
            "last_change": f"added Spock node {name} via {source.name}",
            "failed_node": "",
            "run_id": log.run_id,
        })

        duration = round(time.time() - started, 1)
        log.banner(f"Spock node {name} added in {duration}s")
        log.info(f"  psql -h {node.address} -p {node.pg_port} -U {plan.db_user} "
                 f"-d {plan.db_name}    # or: psql service={name}")
        log.info("")
        log.info(f"  Cluster is now {len(plan.spock_nodes)} Spock node(s): "
                 f"{', '.join(n.name for n in plan.spock_nodes)}")
        if not plan.node(name).standbys:
            log.info(f"  {name} has no standby. Add one with: "
                     f"add-standby --leader {name}")

        return {
            "outcome": "succeeded",
            "cluster": cluster_name,
            "node": name,
            "host": target_host.name,
            "source": source.name,
            "duration": duration,
            "steps": log.steps,
            "warnings": warnings,
            "health": snapshot,
            "plan": plan,
            "log_dir": str(log.root),
        }

    except Exception as exc:
        log.error(f"Adding a node failed — {exc}")
        # Persist the partial state: a half-joined node still has to be
        # inspectable and removable.
        try:
            state.save(plan, extra={
                **metadata,
                "last_change": f"FAILED add-node: {exc}",
                "failed_node": registered,
                "run_id": log.run_id,
            })
        except Exception:
            pass
        return {
            "outcome": "failed",
            "cluster": cluster_name,
            "failure": str(exc),
            "steps": log.steps,
            "warnings": warnings,
            "log_dir": str(log.root),
        }
    finally:
        for executor in executors.values():
            try:
                executor.close()
            except Exception:
                pass
