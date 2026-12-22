"""Host-key verification policy for the SSH executor.

The executor runs every command as root over SSH, so the server's identity must
be checked. These pin that the default refuses a *changed* host key (the on-path
case) while still trusting a never-seen host, that strict mode refuses an unknown
host, and that the explicit opt-out disables checking without loading any
known_hosts. No real connection is made — only the policy wiring is exercised.
"""

import paramiko
import pytest

from aspects.ssh_executor import SSHExecutor


class FakeClient:
    """Records how _apply_host_key_policy configures a paramiko client."""

    def __init__(self):
        self.policy = None
        self.loaded = []

    def set_missing_host_key_policy(self, policy):
        self.policy = policy

    def load_host_keys(self, path):
        self.loaded.append(("host_keys", path))

    def load_system_host_keys(self):
        self.loaded.append(("system", None))


def _executor():
    return SSHExecutor(name="n1", host="h", username="root")


def test_default_mode_is_accept_new(monkeypatch, tmp_path):
    """No env set: trust a new host (AutoAdd) but load known_hosts so a changed
    key is caught by paramiko's own BadHostKeyException."""
    monkeypatch.delenv("PG_CLUSTER_SSH_HOST_KEY_CHECKING", raising=False)
    monkeypatch.setenv("PG_CLUSTER_SSH_KNOWN_HOSTS",
                       str(tmp_path / "known_hosts"))
    client = FakeClient()
    _executor()._apply_host_key_policy(client)
    assert isinstance(client.policy, paramiko.AutoAddPolicy)
    assert any(kind == "host_keys" for kind, _ in client.loaded)


def test_strict_mode_rejects_unknown_hosts(monkeypatch, tmp_path):
    monkeypatch.setenv("PG_CLUSTER_SSH_HOST_KEY_CHECKING", "yes")
    monkeypatch.setenv("PG_CLUSTER_SSH_KNOWN_HOSTS",
                       str(tmp_path / "known_hosts"))
    client = FakeClient()
    _executor()._apply_host_key_policy(client)
    assert isinstance(client.policy, paramiko.RejectPolicy)
    assert any(kind == "host_keys" for kind, _ in client.loaded)


@pytest.mark.parametrize("value", ["no", "off", "false", "0"])
def test_off_mode_disables_verification_without_loading_known_hosts(
        monkeypatch, value):
    monkeypatch.setenv("PG_CLUSTER_SSH_HOST_KEY_CHECKING", value)
    client = FakeClient()
    _executor()._apply_host_key_policy(client)
    assert isinstance(client.policy, paramiko.AutoAddPolicy)
    assert client.loaded == []


def test_known_hosts_is_loaded_from_the_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom_known_hosts"
    monkeypatch.setenv("PG_CLUSTER_SSH_HOST_KEY_CHECKING", "accept-new")
    monkeypatch.setenv("PG_CLUSTER_SSH_KNOWN_HOSTS", str(target))
    client = FakeClient()
    _executor()._apply_host_key_policy(client)
    assert ("host_keys", str(target)) in client.loaded
    # touched into existence so paramiko has a file to read and persist to
    assert target.exists()
