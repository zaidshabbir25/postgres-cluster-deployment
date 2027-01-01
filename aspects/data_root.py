#!/usr/bin/env python3
"""Who owns the data root, and keeping it that way.

The data root defaults to /var/lib/pgedge, and the pgedge-ace package ships
that same directory as pgedge:pgedge. Installing or upgrading the package
therefore takes it away from the database user. Nothing fails at that moment:
the servers already running keep running. Patroni refuses to *start* one,
though, because its pgpass file lives there and it checks that the directory is
writable, so the damage surfaces at the next restart or failover, as an old
leader that never rejoins.

Restoring the owner after our own package operations is not enough, since
anybody can run `dnf upgrade`. So a tmpfiles.d rule goes with it. RPM runs
`systemd-tmpfiles --create` after any transaction that touches a package
shipping a tmpfiles.d file, which pgedge-ace does, and systemd runs it at boot.
"""

import shlex

TMPFILES_RULE = "/etc/tmpfiles.d/pg-cluster-deployment.conf"


def parent_of(node):
    """The directory a node's data directory sits in."""
    return node.data_dir.rstrip("/").rsplit("/", 1)[0] or "/"


def render_rule(data_root, db_user):
    # `z` adjusts a path that exists and never creates one, so the rule is
    # harmless on a host whose data root has since been removed.
    return (
        "# Managed by pg-cluster-deployment\n"
        "# pgedge-ace ships this directory as pgedge:pgedge; Patroni cannot\n"
        "# start PostgreSQL unless the database user can write to it.\n"
        f'z "{data_root}" - {db_user} {db_user} -\n'
    )


def claim(executor, data_root, db_user, node=None):
    """Give the data root to the database user, now and after package updates.

    Only the directory itself. ACE keeps its own subdirectory in there, and
    its service runs as another user.
    """
    quoted = shlex.quote(data_root)
    executor.run(f"mkdir -p {quoted}", node=node)
    executor.run(f"chown {db_user}:{db_user} {quoted}", node=node)
    executor.run("mkdir -p /etc/tmpfiles.d", node=node)
    executor.write_file(TMPFILES_RULE, render_rule(data_root, db_user),
                        owner="root", mode="644", node=node)
