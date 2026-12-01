#!/usr/bin/env python3
"""The data model every layer agrees on.

A ClusterPlan is the single description of what is being deployed: which hosts
exist, which nodes land on them, which ports they use, who stands by for whom,
and where etcd lives. Deployment writes it, reports read it, and the dashboard
polls against it — so it serialises cleanly to JSON and back.
"""

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

# Roles a node can hold.
ROLE_SPOCK = "spock"      # a multi-master Spock node, cross-wired to its peers
ROLE_STANDBY = "standby"  # a Patroni physical standby of one Spock node


@dataclass
class Host:
    """A machine we can run commands on."""

    name: str
    address: str
    # What peers should dial. Equal to address unless that is a loopback name,
    # which Patroni rejects in connect_address.
    advertise_address: str = ""
    username: str = "root"
    key_file: Optional[str] = None
    port: int = 22
    local: bool = False
    description: str = ""

    # Filled in during deployment once the host has been probed.
    family: str = ""          # 'rhel' | 'deb'
    platform: Dict[str, Any] = field(default_factory=dict)
    bin_dir: str = ""
    is_etcd_member: bool = False

    def to_dict(self, redact_key=True):
        """Serialise this host.

        `key_file` is dropped by default, because the same method renders the
        HTML reports and those get shared around. Saved state is the exception
        and asks for it: every day-two operation reloads the plan to reach the
        hosts, and without the key path it falls back to the ssh agent, which
        on a machine that has none fails with an error about the key rather
        than about the state that lost it.
        """
        payload = asdict(self)
        if redact_key:
            payload.pop("key_file", None)
        return payload


@dataclass
class Node:
    """One PostgreSQL instance in the cluster."""

    name: str
    role: str
    host: str                 # Host.name this node runs on
    address: str              # address clients and peers connect to
    pg_port: int
    restapi_port: int
    data_dir: str
    scope: str                # Patroni scope; standbys share their leader's
    config_file: str
    pgpass_file: str
    # Routable form of `address` for Patroni's connect_address, which rejects
    # loopback names. Empty means `address` is already routable.
    advertise_address: str = ""
    # Set only when this node's Spock differs from the cluster's; empty means
    # it follows ClusterPlan.spock_major.
    spock_major: str = ""
    # Per-scope replication mode, for a leader whose scope differs from the
    # cluster default. Empty means it follows ClusterPlan.synchronous_mode.
    synchronous_mode: str = ""
    synchronous_node_count: int = 0
    leader: Optional[str] = None   # for standbys: the Spock node they follow
    standbys: List[str] = field(default_factory=list)  # for Spock nodes

    # Filled in during deployment.
    family: str = ""
    bin_dir: str = ""
    pg_version: str = ""

    @property
    def is_spock(self):
        return self.role == ROLE_SPOCK

    @property
    def is_standby(self):
        return self.role == ROLE_STANDBY

    def dsn(self, db_name, db_user, db_password=None, host=None):
        """Build a libpq DSN for this node.

        The password is included when given because zodan's procedures pass the
        DSN through dblink from inside the server, where .pgpass on the client
        side is not in play.
        """
        parts = [
            f"host={host or self.address}",
            f"port={self.pg_port}",
            f"dbname={db_name}",
            f"user={db_user}",
        ]
        if db_password:
            parts.append(f"password={db_password}")
        return " ".join(parts)

    def to_dict(self):
        return asdict(self)


@dataclass
class ClusterPlan:
    """Everything needed to deploy, report on, or monitor one cluster."""

    cluster_name: str
    db_name: str = "postgres"
    db_user: str = "postgres"
    db_password: str = "postgres"

    pg_major: str = "17"
    pg_version: str = ""           # discovered at deploy time (e.g. 17.11)
    spock_major: str = "50"
    repo_channel: str = "release"
    deploy_mode: str = "packages"  # 'packages' | 'source'

    node_count: int = 2
    standby_of: List[str] = field(default_factory=list)  # Spock nodes to shadow

    base_pg_port: int = 5432
    base_restapi_port: int = 8008
    data_root: str = "/var/lib/pgedge"

    zodan_sql: str = ""

    # Replication mode for the Patroni scopes, as Patroni names it:
    # "off" (asynchronous), "on" (synchronous) or "quorum". Patroni owns
    # synchronous_standby_names; these settings live in the DCS, so changing
    # them on a running cluster means patronictl edit-config, not a file.
    synchronous_mode: str = "off"
    synchronous_node_count: int = 1
    synchronous_mode_strict: bool = False

    # Synchronous commit *between Spock edge nodes* (the "Edge Nodes — Sync"
    # shape): a write waits for a peer's apply before committing, so RPO is 0
    # across the multi-master mesh rather than only to a physical standby.
    # "off" (the default) leaves the mesh asynchronous. "on" makes the
    # framework own synchronous_standby_names for each Spock scope, folding the
    # peers' apply connections (sub_<node>_<peer>) in beside any physical
    # standby. It requires Patroni's own synchronous_mode to be off for those
    # scopes, because Patroni rejects a hand-written synchronous_standby_names
    # when it is managing one. edge_sync_count is the quorum: how many of the
    # listed standbys/peers a commit waits for (ANY N). Added with defaults so
    # state files written before edge-sync still load.
    edge_sync: str = "off"
    edge_sync_count: int = 1

    # Who runs PostgreSQL on each node. "patroni" (the default, and what
    # every state file written before this field existed means): each Spock
    # node leads a Patroni scope, etcd holds the DCS, and standbys can be
    # promoted. "none": the tool initialises each node itself and starts it
    # with pg_ctl -- no etcd, no standbys, no automatic failover, and a node
    # that dies stays down until `service start` is run. Spock is the same
    # either way; only the layer under it changes.
    ha: str = "patroni"

    etcd_endpoints: List[str] = field(default_factory=list)
    extra_hba_cidrs: List[str] = field(default_factory=list)

    hosts: List[Host] = field(default_factory=list)
    nodes: List[Node] = field(default_factory=list)

    source_build: Dict[str, Any] = field(default_factory=dict)

    # Server logging settings, overriding patroni_management.LOG_PARAMETERS.
    # Empty means the defaults, which is what almost every cluster wants.
    log_parameters: Dict[str, Any] = field(default_factory=dict)

    # Optional extensions, as [{"name", "mode", "ref"}, ...]. Empty is the
    # default and means the deployment never touches them. See
    # aspects/pg_extensions.py for what the entries mean.
    pg_extensions: List[Dict[str, Any]] = field(default_factory=list)

    # Retarget a Spock node's peers from Patroni itself when its standby is
    # promoted, instead of leaving it to --repair-failover by hand. Off by
    # default: it is a cluster-wide action triggered by one node's promotion,
    # which is a thing to opt into. See aspects/failover_callback.py.
    auto_repair_failover: bool = False

    run_id: str = ""

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    def host(self, name):
        for host in self.hosts:
            if host.name == name:
                return host
        raise KeyError(f"unknown host {name!r}")

    def node(self, name):
        for node in self.nodes:
            if node.name == name:
                return node
        raise KeyError(f"unknown node {name!r}")

    @property
    def uses_patroni(self):
        """Patroni and etcd run the nodes (the default). False means pg_ctl."""
        return (self.ha or "patroni").strip().lower() != "none"

    @property
    def spock_nodes(self):
        return [n for n in self.nodes if n.is_spock]

    @property
    def standby_nodes(self):
        return [n for n in self.nodes if n.is_standby]

    @property
    def etcd_hosts(self):
        return [h for h in self.hosts if h.is_etcd_member]

    def nodes_on(self, host_name):
        return [n for n in self.nodes if n.host == host_name]

    def scopes(self):
        """Patroni scopes in the cluster, each mapped to its members."""
        grouped = {}
        for node in self.nodes:
            grouped.setdefault(node.scope, []).append(node)
        return grouped

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_dict(self, redact_key=True):
        payload = asdict(self)
        payload["hosts"] = [h.to_dict(redact_key=redact_key) for h in self.hosts]
        payload["nodes"] = [n.to_dict() for n in self.nodes]
        # The password is a deployment input, not something to persist into a
        # report or state file that gets shared around.
        payload["db_password"] = "***"
        return payload

    @classmethod
    def from_dict(cls, payload, db_password=None):
        data = dict(payload)
        hosts = [Host(**h) for h in data.pop("hosts", [])]
        nodes = [Node(**n) for n in data.pop("nodes", [])]
        if db_password is not None:
            data["db_password"] = db_password
        elif data.get("db_password") == "***":
            data["db_password"] = ""
        plan = cls(**data)
        plan.hosts = hosts
        plan.nodes = nodes
        return plan

    def _extensions_line(self):
        """The optional extensions, as the --pg-extensions value that asked
        for them. Kept here rather than imported so the model stays leaf."""
        if not self.pg_extensions:
            return "none"
        parts = []
        for item in self.pg_extensions:
            text = f"pgedge-{item.get('name')}:{item.get('mode')}"
            if item.get("ref"):
                text += f"@{item['ref']}"
            parts.append(text)
        return ", ".join(parts)

    def summary_lines(self):
        """Human-readable plan, printed before the deployment starts."""
        lines = [
            f"Cluster        : {self.cluster_name}",
            f"Deployment     : {self.deploy_mode}"
            + (f" (channel {self.repo_channel})" if self.deploy_mode == "packages" else ""),
            f"PostgreSQL     : {self.pg_major}"
            + (f" ({self.pg_version})" if self.pg_version else ""),
            f"Spock          : spock{self.spock_major}",
            f"Extensions     : {self._extensions_line()}",
            f"Database       : {self.db_name} as {self.db_user}",
            f"Hosts          : {len(self.hosts)}",
            f"Spock nodes    : {len(self.spock_nodes)}",
            f"Standby nodes  : {len(self.standby_nodes)}",
        ]
        if self.uses_patroni:
            lines.append(
                f"etcd           : {', '.join(self.etcd_endpoints) or 'not planned yet'}")
        else:
            lines.append(
                "HA             : none — PostgreSQL started with pg_ctl, no "
                "Patroni or etcd, no standbys, no automatic failover")
        lines.append("")
        # Imported here, not at module scope: the model is a leaf that
        # everything else builds on, and this reaches back into the aspects
        # that know about packages, prefixes and version pins.
        from aspects import components

        lines += components.summary_lines(self)
        widths = (10, 9, 16, 16, 7, 6, 18, 7)
        lines += [
            "",
            f"{'NODE':<10} {'ROLE':<9} {'HOST':<16} {'ADDRESS':<16} "
            f"{'PG':<7} {'API':<6} {'SCOPE':<18} FOLLOWS",
            " ".join("-" * width for width in widths),
        ]
        for node in self.nodes:
            # Without Patroni there is no REST API and no scope to show.
            api = node.restapi_port if self.uses_patroni else "-"
            scope = node.scope if self.uses_patroni else "-"
            lines.append(
                f"{node.name:<10} {node.role:<9} {node.host:<16} {node.address:<16} "
                f"{node.pg_port:<7} {api:<6} {scope:<18} "
                f"{node.leader or '-'}"
            )
        return lines
