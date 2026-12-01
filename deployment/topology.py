#!/usr/bin/env python3
"""Turn an inventory plus a node count into a concrete cluster layout.

Placement rules, in priority order:

1. One Spock node per host. Spock nodes are the multi-master participants; two
   of them on one machine share a failure domain and buy nothing.
2. When nodes outnumber hosts, pack the surplus onto the least-loaded hosts and
   give them distinct ports (5432, 5433, ...). This is what makes a one-VM
   demo possible without a separate code path. Ports are counted per *machine*
   (address + SSH port), not per inventory entry, so two entries that name the
   same box — "na" and "nb" both pointing at localhost — still get 5432 and
   5433 instead of colliding on 5432.
3. A standby always goes on a *different* host from the node it follows, if
   there is one. A standby sharing its leader's machine cannot survive the
   failure it exists to survive — so when that is unavoidable the plan says so
   out loud rather than quietly pretending to be highly available.
"""

from aspects import etcd_management, platform_detect
from aspects.patroni_management import normalise_sync_mode as patroni_sync_mode
from aspects.cluster_model import ClusterPlan, Node, ROLE_SPOCK, ROLE_STANDBY

DEFAULT_DATA_ROOT = "/var/lib/pgedge"


class TopologyError(ValueError):
    pass


#: Who runs PostgreSQL on the nodes: Patroni with etcd, or nothing but pg_ctl.
HA_MODES = ("patroni", "none")


def node_names(count):
    """n1, n2, ... — the naming the zodan procedures and Patroni scopes use."""
    return [f"n{index}" for index in range(1, count + 1)]


def standby_name(leader_name, ordinal=1):
    return f"{leader_name}s{ordinal}"


def machine_key(host):
    """Identify the physical machine behind a host entry.

    Two inventory entries may describe the same box under different names
    (a common shortcut for a laptop test cluster). Everything that has to be
    unique per machine — PostgreSQL ports, Patroni REST ports, etcd members —
    keys on this rather than on Host.name.
    """
    return (host.address.strip().lower(), int(host.port or 22))


def plan_cluster(hosts, cluster_name, node_count, standby_of=None,
                 db_name="postgres", db_user="postgres", db_password="postgres",
                 pg_major="17", pg_version="", spock_major="50",
                 repo_channel="release", deploy_mode="packages",
                 base_pg_port=5432, base_restapi_port=8008,
                 data_root=DEFAULT_DATA_ROOT, extra_hba_cidrs=None,
                 source_build=None, zodan_sql="", run_id="",
                 synchronous_mode="off", synchronous_node_count=1,
                 synchronous_mode_strict=False, pg_extensions=None,
                 auto_repair_failover=False,
                 edge_sync="off", edge_sync_count=1, ha="patroni"):
    """Build the ClusterPlan. Returns (plan, warnings)."""
    if not hosts:
        raise TopologyError("no hosts available — check the inventory")
    if node_count < 1:
        raise TopologyError(f"node count must be at least 1, got {node_count}")
    ha = (ha or "patroni").strip().lower()
    if ha not in HA_MODES:
        raise TopologyError(
            f"ha must be one of {', '.join(HA_MODES)}, not {ha!r}")
    uses_patroni = ha != "none"

    warnings = []
    names = node_names(node_count)

    standby_of = [s.strip() for s in (standby_of or []) if s.strip()]
    if standby_of and not uses_patroni:
        # A standby is cloned, streamed to and promoted by Patroni; without
        # it there is nothing to make one, so this is refused up front
        # rather than deployed as a replica nobody can fail over to.
        raise TopologyError(
            f"standbys for {', '.join(standby_of)} need Patroni: a cluster "
            f"deployed without it (--no-patroni) has Spock nodes only. Drop "
            f"--standby, or deploy with Patroni."
        )
    unknown = [name for name in standby_of if name not in names]
    if unknown:
        raise TopologyError(
            f"cannot add a standby for unknown node(s) {', '.join(unknown)}; "
            f"this cluster has {', '.join(names)}"
        )

    # --- assign hosts -------------------------------------------------
    host_by_name = {host.name: host for host in hosts}
    load = {host.name: 0 for host in hosts}
    assignment = {}  # node name -> host name

    for index, name in enumerate(names):
        host = hosts[index % len(hosts)]
        assignment[name] = host.name
        load[host.name] += 1

    if node_count > len(hosts):
        warnings.append(
            f"{node_count} Spock nodes across {len(hosts)} host(s): some hosts "
            f"carry several nodes on separate ports, so they share a failure "
            f"domain. Add hosts to the inventory for a fully distributed cluster."
        )

    standby_entries = []
    for leader in standby_of:
        leader_host = host_by_name[assignment[leader]]
        # "A different host" means a different machine: an entry that merely
        # carries another name but the same address is the same failure domain.
        candidates = [h for h in hosts
                      if machine_key(h) != machine_key(leader_host)]
        if candidates:
            target = min(candidates, key=lambda h: load[h.name])
        else:
            target = leader_host
            warnings.append(
                f"standby for {leader} shares {target.address} with its leader — "
                f"only one machine is available, so losing it loses both. "
                f"This is a test topology, not an HA one."
            )
        name = standby_name(leader)
        assignment[name] = target.name
        load[target.name] += 1
        standby_entries.append((name, leader))

    # --- allocate ports per machine -----------------------------------
    # Ports are assigned in the order nodes were placed, so a given inventory
    # and node count always produce the same layout. The counter is per
    # machine, so every instance sharing a box gets its own pair of ports even
    # when the inventory lists that box several times under different names.
    ordered = names + [name for name, _ in standby_entries]
    per_machine_index = {}
    ports = {}
    for name in ordered:
        key = machine_key(host_by_name[assignment[name]])
        offset = per_machine_index.get(key, 0)
        ports[name] = (base_pg_port + offset, base_restapi_port + offset)
        per_machine_index[key] = offset + 1

    aliases = {}
    for host in hosts:
        aliases.setdefault(machine_key(host), []).append(host.name)
    for (address, _), shared in aliases.items():
        if len(shared) > 1:
            warnings.append(
                f"inventory entries {', '.join(shared)} all point at {address}, "
                f"so they are one machine: their nodes share it on separate "
                f"ports and give no host-failure protection. List the box once "
                f"and let --nodes place several nodes on it."
            )

    # --- build nodes --------------------------------------------------
    nodes = []

    for name in names:
        host = host_by_name[assignment[name]]
        pg_port, restapi_port = ports[name]
        nodes.append(
            Node(
                name=name,
                role=ROLE_SPOCK,
                host=host.name,
                address=host.address,
                pg_port=pg_port,
                restapi_port=restapi_port,
                data_dir=f"{data_root}/{name}",
                # Every Spock node is its own Patroni scope: it may only fail
                # over into its own physical standby, never into a peer.
                scope=f"{cluster_name}-{name}",
                config_file=(f"/etc/patroni/{name}.yml" if uses_patroni
                             else f"{data_root}/{name}/postgresql.conf"),
                pgpass_file=f"{data_root}/pgpass_{name}",
                standbys=[],
            )
        )

    for name, leader in standby_entries:
        host = host_by_name[assignment[name]]
        pg_port, restapi_port = ports[name]
        leader_node = next(n for n in nodes if n.name == leader)
        leader_node.standbys.append(name)
        nodes.append(
            Node(
                name=name,
                role=ROLE_STANDBY,
                host=host.name,
                address=host.address,
                pg_port=pg_port,
                restapi_port=restapi_port,
                data_dir=f"{data_root}/{name}",
                scope=leader_node.scope,
                config_file=f"/etc/patroni/{name}.yml",
                pgpass_file=f"{data_root}/pgpass_{name}",
                leader=leader,
            )
        )

    # --- etcd ---------------------------------------------------------
    # Only Patroni needs a DCS; without it no host is a member and no etcd
    # is installed, configured or started.
    if uses_patroni:
        etcd_members, etcd_note = etcd_management.select_members(hosts)
        member_names = {host.name for host in etcd_members}
        if len(etcd_members) == 1:
            warnings.append(etcd_note)
    else:
        etcd_members, member_names = [], set()
    for host in hosts:
        host.is_etcd_member = host.name in member_names

    plan = ClusterPlan(
        cluster_name=cluster_name,
        db_name=db_name,
        db_user=db_user,
        db_password=db_password,
        pg_major=str(pg_major),
        pg_version=pg_version,
        spock_major=str(spock_major),
        repo_channel=repo_channel,
        deploy_mode=deploy_mode,
        node_count=node_count,
        standby_of=standby_of,
        base_pg_port=base_pg_port,
        base_restapi_port=base_restapi_port,
        data_root=data_root,
        zodan_sql=zodan_sql,
        synchronous_mode=patroni_sync_mode(synchronous_mode),
        synchronous_node_count=int(synchronous_node_count or 1),
        synchronous_mode_strict=bool(synchronous_mode_strict),
        edge_sync=str(edge_sync or "off").strip().lower(),
        ha=ha,
        edge_sync_count=int(edge_sync_count or 1),
        auto_repair_failover=bool(auto_repair_failover),
        etcd_endpoints=etcd_management.endpoints(etcd_members),
        extra_hba_cidrs=list(extra_hba_cidrs or []),
        hosts=list(hosts),
        nodes=nodes,
        source_build=source_build or {},
        pg_extensions=list(pg_extensions or []),
        run_id=run_id,
    )

    _check_port_collisions(plan)
    warnings.extend(check_synchronous(plan))
    warnings.extend(check_edge_sync(plan))
    return plan, warnings


def check_synchronous(plan):
    """Report where the requested replication mode cannot do what it says."""
    if plan.synchronous_mode == "off":
        return []

    notes = []
    without = [n.name for n in plan.spock_nodes if not n.standbys]
    if without:
        notes.append(
            f"synchronous replication was requested, but "
            f"{', '.join(without)} "
            f"{'has' if len(without) == 1 else 'have'} no standby — "
            f"{'that scope stays' if len(without) == 1 else 'those scopes stay'} "
            f"asynchronous until one is added (./pg_deploy_cluster.sh "
            f"--add-node <name> --role standby --leader <node>)"
        )
    for node in plan.spock_nodes:
        if node.standbys and plan.synchronous_node_count > len(node.standbys):
            notes.append(
                f"{node.scope} asks for {plan.synchronous_node_count} "
                f"synchronous standbys but has {len(node.standbys)}; Patroni "
                f"reduces the count to what exists"
            )
    if plan.synchronous_mode_strict:
        notes.append(
            "synchronous_mode_strict is on: a scope whose standby is down "
            "refuses writes rather than falling back to asynchronous"
        )
    return notes


def check_edge_sync(plan):
    """Report what turning on synchronous edge commit implies.

    edge_sync and Patroni's own synchronous_mode cannot both drive
    synchronous_standby_names, so when edge_sync is on the framework owns the
    GUC and Patroni runs the scope asynchronously — which means the physical
    standby is folded into the same quorum rather than managed by Patroni.
    These are consequences to surface, not errors: an operator asked for RPO 0
    across the mesh and should see what that costs.
    """
    if getattr(plan, "edge_sync", "off") != "on":
        return []

    notes = []
    peers = len(plan.spock_nodes)
    if peers < 2:
        # Not an error here — plan_cluster can build a one-node cluster — but a
        # single node has no peer to commit to, so edge-sync does nothing.
        notes.append(
            f"edge_sync is on but the cluster has {peers} Spock node(s); "
            f"with no peer to commit to it has no effect until a second node "
            f"is added"
        )
    if plan.synchronous_mode != "off":
        notes.append(
            "edge_sync owns synchronous_standby_names, so Patroni's "
            f"synchronous_mode ({plan.synchronous_mode!r}) is disabled for "
            "every Spock scope; a physical standby is folded into the edge "
            "quorum instead of being managed by Patroni"
        )
    notes.append(
        f"edge_sync quorum is ANY {plan.edge_sync_count}: a write blocks until "
        f"{plan.edge_sync_count} of each scope's peers (and standby) confirm "
        f"apply — a write cannot commit while that many are unreachable"
    )
    return notes


def _check_port_collisions(plan):
    """Fail early if two nodes on one host would claim the same port."""
    seen = {}
    for node in plan.nodes:
        machine = machine_key(plan.host(node.host))
        for label, port in (("postgres", node.pg_port),
                            ("patroni REST", node.restapi_port)):
            key = (machine, label, port)
            if key in seen:
                raise TopologyError(
                    f"port collision on {machine[0]}: {node.name} and "
                    f"{seen[key]} both want {label} port {port}"
                )
            seen[key] = node.name

    # etcd's ports are fixed, so a node landing on one is a configuration error.
    reserved = {etcd_management.CLIENT_PORT, etcd_management.PEER_PORT}
    for node in plan.nodes:
        for port in (node.pg_port, node.restapi_port):
            if port in reserved and plan.host(node.host).is_etcd_member:
                raise TopologyError(
                    f"{node.name} would use port {port} on {node.host}, which "
                    f"etcd reserves. Choose a different --base-port."
                )


def apply_platform(plan, host, platform_info, advertise_address=""):
    """Record a probed host's platform on the plan and its nodes."""
    host.platform = platform_info
    host.family = platform_info["family"]
    host.advertise_address = advertise_address or host.address

    if plan.deploy_mode == "source":
        from aspects import source_build
        host.bin_dir = source_build.bin_dir(plan.pg_major)
    else:
        host.bin_dir = platform_detect.pg_bin_dir(host.family, plan.pg_major)

    for node in plan.nodes_on(host.name):
        node.family = host.family
        node.bin_dir = host.bin_dir
        node.advertise_address = host.advertise_address
    return host.bin_dir


def describe_standby_choice(plan):
    """Explain each standby's placement, for the report and the summary."""
    lines = []
    for node in plan.standby_nodes:
        leader = plan.node(node.leader)
        same_host = node.host == leader.host
        lines.append(
            f"{node.name} follows {leader.name}: "
            + (
                f"same host ({node.host}) — no host-failure protection"
                if same_host
                else f"{node.host} vs leader on {leader.host} — survives host loss"
            )
        )
    return lines
