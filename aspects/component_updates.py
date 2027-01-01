#!/usr/bin/env python3
"""Is anything a cluster installed out of date, and what is the newer version?

Every component a cluster runs arrives one of two ways, and "what is the latest"
is a different question for each:

  * **packages** — the newest version is whatever the configured pgEdge
    repository now offers for that package. `dnf --showduplicates list` / `apt-cache
    madison` enumerate them; the highest is the candidate.
  * **source** — the newest version is the highest release tag on the component's
    own GitHub repository, read with `git ls-remote --tags`. A clone built from
    `main` has no tag of its own, so the installed side is the component's real
    version (its extension version, the server's version, or `ace --version`),
    compared against that highest tag.

So this module answers, per component: how it was installed, what version is on
the node now, and what version is available — leaving the deployment layer to
decide whether to act and to do the installing. Nothing here opens an SSH
connection of its own; like the rest of `aspects`, every probe takes an executor.

The comparison is deliberately lenient about packaging noise (an `.el9` dist tag,
a `-1.jammy` revision, a leading `v` on a tag) so an RPM, a DEB and a git tag for
the same upstream release compare equal.
"""

import re

from aspects import (components, configure_repository, package_management,
                     pg_extensions, pg_server_management, platform_detect,
                     repositories, source_build)

# What the three kinds of component are, for deciding how to probe and upgrade.
KIND_SERVER = "server"
KIND_SPOCK = "spock"
KIND_EXTENSION = "extension"
KIND_TOOL = "tool"


# ---------------------------------------------------------------------------
# Version comparison
# ---------------------------------------------------------------------------


def version_tuple(version):
    """A sortable tuple for an arbitrary component version or tag.

    Handles plain semver ('6.0.3'), a leading 'v' ('v6.0.3'), a packaged
    version ('6.0.3-1.el9') and a PostgreSQL minor ('17.11'). A pre-release
    marker (alpha/beta/rc) sorts below the release it leads up to, the way
    6.0.3-rc1 precedes 6.0.3.
    """
    text = package_management.normalize_version(version)
    if not text:
        return (0,)
    text = text.lstrip("v")
    head = re.split(r"[-+]", text, maxsplit=1)[0]
    numbers = tuple(int(n) for n in re.findall(r"\d+", head)) or (0,)
    # A pre-release tail drags the release down by one hair, below the final.
    pre = re.search(r"(alpha|beta|rc)\.?(\d*)", text)
    if pre:
        rank = {"alpha": -3, "beta": -2, "rc": -1}[pre.group(1)]
        return numbers + (rank, int(pre.group(2) or 0))
    return numbers + (0, 0)


def is_newer(candidate, installed):
    """Is `candidate` a strictly newer version than `installed`?

    False when either is unknown: a comparison we cannot make is never an
    upgrade we claim is available.
    """
    if not candidate or not installed:
        return False
    return version_tuple(candidate) > version_tuple(installed)


# ---------------------------------------------------------------------------
# What a cluster is made of
# ---------------------------------------------------------------------------


class Component:
    """One upgradable thing: how it was installed and how to name it."""

    def __init__(self, key, label, kind, mode, *, repo="", package_name="",
                 ext_name="", binary=""):
        self.key = key              # what `<component> upgrade` takes
        self.label = label          # how it reads in the table
        self.kind = kind
        self.mode = mode            # 'packages' or 'source'
        self.repo = repo            # git remote, for a source component
        self.package_name = package_name
        self.ext_name = ext_name    # pg_extension row name, for an in-DB thing
        self.binary = binary        # for a tool

    @property
    def is_source(self):
        return self.mode == "source"


def _spock_package(family, spock_major, pg_major):
    if (family or "rhel") == "rhel":
        return f"pgedge-spock{spock_major}_{pg_major}"
    return f"pgedge-postgresql-{pg_major}-spock{spock_major}"


def components_of(plan):
    """The upgradable components of a cluster, in table order.

    PostgreSQL and Spock are always there; the optional add-ons are whatever
    `--pg-extensions` asked for. A component's mode is the cluster's own deploy
    mode, except an add-on that was pinned to a different mode in its selection.
    """
    family = None
    for host in plan.hosts:
        family = host.family or family
    family = family or "rhel"
    pg_major = plan.pg_major
    mode = plan.deploy_mode

    listing = [
        Component(
            "postgresql", "PostgreSQL", KIND_SERVER, mode,
            package_name=components._server_package(family, pg_major),
        ),
        Component(
            "spock", f"spock{plan.spock_major}", KIND_SPOCK, mode,
            repo=repositories.repo_for("spock"), ext_name="spock",
            package_name=_spock_package(family, plan.spock_major, pg_major),
        ),
    ]

    for item in pg_extensions.selections_of(plan):
        spec = pg_extensions.CATALOG[item["name"]]
        listing.append(Component(
            spec.name, spec.name,
            KIND_TOOL if spec.is_tool else KIND_EXTENSION,
            item["mode"],
            repo=repositories.repo_for(spec.name),
            package_name=spec.package(family, pg_major),
            ext_name="" if spec.is_tool else spec.name,
            binary=spec.binary or spec.name,
        ))
    return listing


def find(plan, key):
    """The component a user named, or None. Accepts the pgedge- prefix too."""
    wanted = str(key or "").strip().lower()
    aliases = {wanted, wanted.replace("pgedge-", "").replace("pgedge_", "")}
    if wanted in ("postgres", "postgresql", "pg"):
        aliases |= {"postgresql"}
    for component in components_of(plan):
        if component.key in aliases or component.label.lower() in aliases:
            return component
    return None


# ---------------------------------------------------------------------------
# Installed version, per component
# ---------------------------------------------------------------------------


def installed_version(executor, plan, component, node=None, host_name=None):
    """What version of this component is in place now.

    For a packaged component the package version is the honest answer, and it
    compares directly against the repository candidate. For a source component
    the real version is the server's, the extension's, or the tool's — there is
    no package to ask.
    """
    host_name = host_name or (node.host if node else None)
    if component.mode == "packages":
        return package_management.installed_version(
            executor, _family(plan, host_name), component.package_name,
            node=host_name,
        ) or ""

    if component.kind == KIND_SERVER:
        return pg_server_management.server_version(
            executor, node.bin_dir, node=node.name) or ""
    if component.kind == KIND_TOOL:
        ok, output = executor.try_run(
            f"{component.binary} --version 2>&1 | head -1", node=host_name)
        return _version_from(output) if ok else ""
    # An in-database extension (spock, lolor, snowflake): its extversion.
    return pg_server_management.scalar(
        executor, node.bin_dir, node.pg_port, plan.db_user,
        f"SELECT extversion FROM pg_extension WHERE extname = "
        f"'{component.ext_name}';",
        dbname=plan.db_name, node=node.name, default="") or ""


# ---------------------------------------------------------------------------
# Latest available version
# ---------------------------------------------------------------------------


def refresh_metadata(executor, family, node=None):
    """Refresh the package index so a candidate query is not stale."""
    pm = platform_detect.package_manager(family)
    executor.try_run(pm["refresh"], node=node, timeout=300)


def latest_package_version(executor, family, package, node=None):
    """The highest version of a package the configured repository offers, or ''."""
    raw = configure_repository.available_versions(
        executor, family, package, node=node)
    best = ""
    for line in raw.splitlines():
        if package not in line:
            continue
        if family == "rhel":
            parts = line.split()
            version = parts[1] if len(parts) >= 2 else ""
        else:
            fields = [f.strip() for f in line.split("|")]
            version = fields[1] if len(fields) >= 2 else ""
        if version and (not best or is_newer(version, best)):
            best = version
    return best


def latest_github_tag(executor, repo, node=None):
    """The highest release tag on a GitHub repository, or ('', '').

    Returns (tag, version) — the tag as upstream names it (what a checkout
    takes) and its bare version (what the table shows). Tags that are not
    versions are ignored.
    """
    ok, output = executor.try_run(
        f"git ls-remote --tags --refs {repo} 2>/dev/null", node=node,
        timeout=120)
    if not ok:
        return "", ""
    best_tag, best_version = "", ""
    for line in output.splitlines():
        match = re.search(r"refs/tags/(\S+)", line)
        if not match:
            continue
        tag = match.group(1)
        version = _version_from(tag)
        if not version or not re.match(r"^v?\d", tag):
            continue
        if not best_version or is_newer(version, best_version):
            best_tag, best_version = tag, version
    return best_tag, best_version


def latest_version(executor, plan, component, node=None, host_name=None):
    """The newest version available, and (for source) the tag that names it.

    Returns (version, ref). `ref` is the git tag to build for a source upgrade;
    it is empty for a packaged component, where the package manager picks the
    version. A source-built server returns ('', '') — a PostgreSQL minor bump
    there means rebuilding from a tarball, which this tool does not drive.
    """
    host_name = host_name or (node.host if node else None)
    if component.mode == "packages":
        return latest_package_version(
            executor, _family(plan, host_name), component.package_name,
            node=host_name), ""
    if component.kind == KIND_SERVER:
        return "", ""
    tag, version = latest_github_tag(executor, component.repo, node=host_name)
    return version, tag


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _family(plan, host_name):
    if host_name:
        try:
            return plan.host(host_name).family or "rhel"
        except Exception:
            pass
    for host in plan.hosts:
        if host.family:
            return host.family
    return "rhel"


def _version_from(text):
    """Pull a version out of a `--version` line or a tag ('ace v1.2.0' -> '1.2.0')."""
    match = re.search(r"(\d+(?:\.\d+){1,3}(?:[-.]?(?:alpha|beta|rc)\.?\d*)?)",
                      str(text or ""))
    return match.group(1) if match else ""
