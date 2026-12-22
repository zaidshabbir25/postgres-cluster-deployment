#!/usr/bin/env python3
"""`pkill -f` must not find the shell that runs it.

Every command reaches a host inside `bash -c '<command>'`, so the pattern is
part of a running process's command line. A plain one makes pkill kill its own
session, which the SSH layer reports as a dropped connection and retries, and
makes a pgrep check succeed with nothing running.
"""

import shlex
import subprocess
import uuid

from aspects import patroni_management, service_management
from tests.conftest import FakeExecutor


def found(text):
    # The trailing `; exit $?` keeps bash alive as pgrep's parent, as sudo is
    # on a real host, instead of letting it exec pgrep in its own place.
    pattern = service_management.process_pattern(text)
    return subprocess.run(
        ["bash", "-c", f"pgrep -f {pattern} >/dev/null; exit $?"]
    ).returncode == 0


def test_the_pattern_finds_the_process_but_never_its_own_shell():
    name = f"patroni /etc/patroni/{uuid.uuid4().hex}.yml"
    assert not found(name)

    process = subprocess.Popen(
        ["bash", "-c", f"exec -a {shlex.quote(name)} sleep 30"])
    try:
        for _ in range(100):
            if found(name):
                break
        assert found(name)
    finally:
        process.kill()
        process.wait()


def test_the_text_is_matched_literally():
    """n1.yml must not match n1xyml: the dot is part of a file name."""
    assert service_management.process_pattern("patroni /etc/n1.yml") == \
        shlex.quote(r"[p]atroni /etc/n1\.yml")


def test_stopping_a_node_uses_a_pattern_that_spares_its_own_shell():
    executor = FakeExecutor()

    patroni_management.stop(executor, "n1")

    kill = next(c for c in executor.commands if "pkill" in c)
    assert "[p]atroni" in kill and "'patroni" not in kill
