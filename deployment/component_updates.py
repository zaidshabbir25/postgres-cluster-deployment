#!/usr/bin/env python3
"""check_updates and `<component> upgrade` for a running cluster.

Two jobs, both read from saved state rather than re-deriving a plan:

  * **check** walks every component the cluster installed, asks what version is
    in place and what version is now available, and reports the ones where the
    second is newer than the first. Read-only.
  * **upgrade** installs or builds the newer version of one named component on
    every host, records it, and then *advises* the restart or extension update
    that makes it live — it does not restart nodes or switch anything over on
    its own. A new shared library is not loaded until PostgreSQL restarts, and
    that restart is the operator's to schedule.

Nothing here is destructive, and `check` costs only a package-index refresh and
a few version probes.
"""

import time

from aspects import (component_updates, data_root, pg_extensions,
                     platform_detect, state)
from aspects.logging_setup import RunLogger, new_run_id
from deployment import node_access, spock_rebuild


class UpdateError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# check_updates
# ---------------------------------------------------------------------------


def check(cluster_name, db_password=None, inventory_path=None, refresh=True,
          run_logger=None):
    """Which installed components have a newer version available.

    Returns {cluster, rows, problems, ok}. Each row is {key, label, mode, kind,
    installed, latest, ref, update}.
    """
    plan, _ = state.load(cluster_name, db_password=db_password,
                         inventory_path=inventory_path)
    plan.db_password = state.resolve_password(plan, explicit=db_password)

    executor_for, cache = node_access.executor_pool(plan, run_logger=run_logger)
    rows, problems = [], []
    refreshed = set()
    try:
        probe_node = (plan.spock_nodes or plan.nodes)[0]
        for component in component_updates.components_of(plan):
            try:
                node = _node_for(plan, component, probe_node)
                executor = executor_for(node.host)
                if refresh and component.mode == "packages":
                    family = _family(plan, node.host, executor)
                    if family not in refreshed:
                        component_updates.refresh_metadata(
                            executor, family, node=node.host)
                        refreshed.add(family)
                installed = component_updates.installed_version(
                    executor, plan, component, node=node)
                latest, ref = component_updates.latest_version(
                    executor, plan, component, node=node)
            except Exception as exc:                 # noqa: BLE001 - reported
                problems.append(f"{component.label}: {exc}")
                continue
            rows.append({
                "key": component.key,
                "label": component.label,
                "mode": component.mode,
                "kind": component.kind,
                "installed": installed,
                "latest": latest,
                "ref": ref,
                "update": component_updates.is_newer(latest, installed),
            })
    finally:
        node_access.close(cache)

    return {
        "cluster": cluster_name,
        "rows": rows,
        "updates": [r for r in rows if r["update"]],
        "problems": problems,
        "ok": not problems,
    }


def format_updates(result):
    """The table check_updates prints: component, installed, latest."""
    rows = result["rows"]
    lines = [f"Available updates — cluster {result['cluster']}", ""]
    if not rows:
        lines.append("  (no components to check)")
        return "\n".join(lines)

    name_w = max([len(r["label"]) for r in rows] + [len("Component")])
    inst_w = max([len(r["installed"] or "-") for r in rows]
                 + [len("Installed version")])
    late_w = max([len(r["latest"] or "-") for r in rows]
                 + [len("Latest version")])

    header = (f"  {'Component':<{name_w}}   {'Installed version':<{inst_w}}   "
              f"{'Latest version':<{late_w}}   Status")
    lines += [header, "  " + "-" * (len(header) - 2)]
    for row in rows:
        installed = row["installed"] or "-"
        latest = row["latest"] or "-"
        if row["update"]:
            status = "update available"
        elif not latest or latest == "-":
            status = "source build — check manually" \
                if row["mode"] == "source" else "unknown"
        else:
            status = "up to date"
        lines.append(
            f"  {row['label']:<{name_w}}   {installed:<{inst_w}}   "
            f"{latest:<{late_w}}   {status}")

    updates = result["updates"]
    lines.append("")
    if updates:
        names = ", ".join(r["label"] for r in updates)
        lines.append(f"  {len(updates)} update(s) available: {names}")
        lines.append(f"  Apply one with: ./pg_deploy_cluster.sh "
                     f"{updates[0]['key']} upgrade")
    else:
        lines.append("  Everything is up to date.")
    if result["problems"]:
        lines += ["", f"Problems ({len(result['problems'])}):"]
        lines += [f"  - {p}" for p in result["problems"]]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# <component> upgrade
# ---------------------------------------------------------------------------


def upgrade(cluster_name, component_key, db_password=None, inventory_path=None,
            run_logger=None):
    """Install or build the newer version of one component on every host.

    Returns a result dict. The restart or extension-update that makes the new
    version live is printed as next steps, never performed here.
    """
    log = run_logger or RunLogger(new_run_id(f"{cluster_name}-upgrade"))
    started = time.time()
    try:
        plan, metadata = state.load(cluster_name, db_password=db_password,
                                    inventory_path=inventory_path)
        plan.db_password = state.resolve_password(plan, explicit=db_password)

        component = component_updates.find(plan, component_key)
        if component is None:
            known = ", ".join(c.key for c in
                              component_updates.components_of(plan))
            raise UpdateError(
                f"{component_key!r} is not a component of this cluster. "
                f"Known: {known}")

        log.banner(f"Upgrading {component.label} on '{cluster_name}'")

        if component.mode == "source":
            result = _upgrade_source(plan, metadata, component, db_password, log)
        else:
            result = _upgrade_packages(plan, component, log)

        result.update({
            "outcome": "succeeded" if result.get("ok", True) else "failed",
            "cluster": cluster_name,
            "component": component.label,
            "duration": round(time.time() - started, 1),
            "log_dir": str(log.root),
        })
        log.banner(f"{component.label} upgrade {result['outcome']} "
                   f"in {result['duration']}s")
        for line in result.get("next_steps", []):
            log.info(f"  {line}")
        return result

    except Exception as exc:                         # noqa: BLE001 - reported
        log.error(f"Upgrade failed — {exc}")
        return {
            "outcome": "failed",
            "cluster": cluster_name,
            "failure": str(exc),
            "log_dir": str(log.root),
        }


def _upgrade_packages(plan, component, log):
    """dnf/apt upgrade the component's package on every host."""
    executor_for, cache = node_access.executor_pool(plan, run_logger=log)
    problems, upgraded = [], []
    try:
        for host in plan.hosts:
            executor = executor_for(host.name)
            family = _family(plan, host.name, executor)
            component_updates.refresh_metadata(executor, family, node=host.name)
            verb = ("dnf upgrade -y" if family == "rhel"
                    else "DEBIAN_FRONTEND=noninteractive apt-get install -y "
                         "--only-upgrade")
            ok, output = executor.try_run(
                f"{verb} {component.package_name}", node=host.name, timeout=3600)
            # pgedge-ace ships the data root as its own; take it back.
            data_root.claim(executor, plan.data_root, plan.db_user,
                            node=host.name)
            if ok:
                upgraded.append(host.name)
                log.info(f"    {host.name}: upgraded {component.package_name}")
            else:
                problems.append(f"{host.name}: {output.strip()[-200:]}")
                log.warn(problems[-1])
    finally:
        node_access.close(cache)

    return {
        "ok": not problems,
        "mode": "packages",
        "hosts": upgraded,
        "problems": problems,
        "next_steps": _next_steps(plan, component),
    }


def _upgrade_source(plan, metadata, component, db_password, log):
    """Build the newer tag onto every host, then advise what makes it live."""
    # Which tag is newest — the same probe check_updates uses.
    executor_for, cache = node_access.executor_pool(plan, run_logger=log)
    try:
        node = _node_for(plan, component, (plan.spock_nodes or plan.nodes)[0])
        executor = executor_for(node.host)
        _, ref = component_updates.latest_version(executor, plan, component,
                                                  node=node)
    finally:
        node_access.close(cache)
    if not ref:
        raise UpdateError(
            f"could not find a newer release tag for {component.label} at "
            f"{component.repo}")

    if component.kind == component_updates.KIND_SPOCK:
        # Spock has its own rebuilder: build on every host, do not restart.
        rebuilt = spock_rebuild.rebuild(
            plan.cluster_name, ref, db_password=db_password, restart=False)
        return {
            "ok": rebuilt["outcome"] != "failed",
            "mode": "source",
            "ref": ref,
            "rebuild": rebuilt,
            "next_steps": _next_steps(plan, component),
        }

    # An add-on (lolor, snowflake, ace): build the new ref on every host.
    selection = [{"name": component.key, "mode": "source", "ref": ref}]
    executor_for, cache = node_access.executor_pool(plan, run_logger=log)
    problems, built = [], []
    try:
        for host in plan.hosts:
            executor = executor_for(host.name)
            try:
                pg_extensions.build_on_host(executor, plan, host, selection,
                                            run_logger=log)
                built.append(host.name)
                log.info(f"    {host.name}: built {component.label}@{ref}")
            except Exception as exc:                 # noqa: BLE001 - reported
                problems.append(f"{host.name}: {exc}")
                log.warn(problems[-1])
    finally:
        node_access.close(cache)

    # Record the ref the cluster now carries for this add-on.
    _record_ref(plan, metadata, component, ref)

    return {
        "ok": not problems,
        "mode": "source",
        "ref": ref,
        "hosts": built,
        "problems": problems,
        "next_steps": _next_steps(plan, component),
    }


def _record_ref(plan, metadata, component, ref):
    """Update the saved selection so state reflects the ref now built."""
    updated = []
    for item in plan.pg_extensions:
        if item["name"] == component.key:
            item = {**item, "mode": "source", "ref": ref}
        updated.append(item)
    plan.pg_extensions = updated
    state.save(plan, extra={**metadata,
                            "last_change": f"upgraded {component.label} to {ref}"})


def _next_steps(plan, component):
    """What the operator must do to make the new version live. Advice only."""
    restart = ("./pg_cluster_ctl.sh service restart --node <node> "
               "--component postgres" if not plan.uses_patroni
               else "./pg_cluster_ctl.sh service restart --node <node>")
    steps = ["The new binaries are in place; they do not load until PostgreSQL "
             "restarts."]
    if component.kind in (component_updates.KIND_SERVER,
                          component_updates.KIND_SPOCK):
        steps += [
            "Restart one scope at a time, standby first, to keep the cluster up:",
            f"  {restart}",
        ]
        if plan.uses_patroni:
            steps.append("  ./pg_cluster_ctl.sh service switchover --node <leader>")
        if component.kind == component_updates.KIND_SPOCK:
            steps.append("Then on every node: ALTER EXTENSION spock UPDATE;")
    elif component.kind == component_updates.KIND_EXTENSION:
        steps += [
            f"Restart every node, then on each: ALTER EXTENSION "
            f"{component.key} UPDATE;",
            f"  {restart}",
        ]
    else:  # a tool (ace): nothing in the database, nothing to restart.
        steps = [f"{component.label} is a command-line tool; the new binary is "
                 f"live now. Confirm with: {component.binary} --version"]
    steps.append("Confirm with: ./pg_deploy_cluster.sh check_updates")
    return steps


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _node_for(plan, component, default_node):
    """The node to probe this component on — a Spock node for anything in-DB."""
    if component.kind in (component_updates.KIND_SPOCK,
                          component_updates.KIND_EXTENSION,
                          component_updates.KIND_SERVER):
        return (plan.spock_nodes or plan.nodes)[0]
    return default_node


def _family(plan, host_name, executor):
    try:
        family = plan.host(host_name).family
    except Exception:
        family = None
    return family or platform_detect.detect(executor)["family"]
