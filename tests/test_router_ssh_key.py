"""The fleet key: read from settings, offered first, and the lock script."""

from __future__ import annotations

import base64
import subprocess

import asyncssh
import pytest

from core.config import settings
from core.services import router_shell


@pytest.fixture
def fleet_key(monkeypatch):
    key = asyncssh.generate_private_key("ssh-ed25519", comment="titan-fleet")
    raw = base64.b64encode(key.export_private_key()).decode()
    monkeypatch.setattr(settings.frp, "ssh_key", type(settings.frp.ssh_key)(raw))
    router_shell._KEY_CACHE.clear()
    yield key
    router_shell._KEY_CACHE.clear()


def test_the_key_is_read_from_base64(fleet_key):
    assert router_shell.fleet_key() is not None
    assert router_shell.fleet_public_key() == fleet_key.export_public_key().decode().strip()


def test_no_key_means_passwords_only(monkeypatch):
    monkeypatch.setattr(settings.frp, "ssh_key", type(settings.frp.ssh_key)(""))
    router_shell._KEY_CACHE.clear()
    assert router_shell.fleet_key() is None
    assert router_shell.fleet_public_key() == ""


def test_a_broken_key_does_not_break_logins(monkeypatch):
    monkeypatch.setattr(settings.frp, "ssh_key", type(settings.frp.ssh_key)("bm90IGEga2V5"))
    router_shell._KEY_CACHE.clear()
    assert router_shell.fleet_key() is None


def test_lock_script_is_valid_sh_and_restarts_dropbear_detached():
    check = subprocess.run(
        ["/bin/sh", "-n"], input=router_shell.LOCK_SCRIPT, text=True, capture_output=True, check=False
    )
    assert check.returncode == 0, check.stderr
    assert "PasswordAuth=off" in router_shell.LOCK_SCRIPT
    assert "( sleep 2; /etc/init.d/dropbear restart )" in router_shell.LOCK_SCRIPT


@pytest.mark.asyncio
async def test_connect_offers_the_key_before_passwords(fleet_key, monkeypatch):
    calls: list[dict] = []

    async def fake_connect(*_args, **kwargs):
        calls.append(kwargs)
        return object()

    monkeypatch.setattr(router_shell.asyncssh, "connect", fake_connect)
    monkeypatch.setattr(router_shell, "passwords_for", lambda _d: ["derived"])
    monkeypatch.setattr(router_shell, "ssh_port_for", lambda _d: 30000)

    class _Device:
        id = 1
        mac = "D4:0D:AB:28:3B:80"

    await router_shell.connect(_Device())

    assert len(calls) == 1
    assert calls[0]["client_keys"] and calls[0]["password"] is None
