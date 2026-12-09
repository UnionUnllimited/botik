"""The test ring commands: one router at a time, with the real address."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.services import firmware, router_shell


@pytest.mark.asyncio
async def test_trial_on_puts_the_trial_address_in(monkeypatch):
    sent: list[str] = []

    async def _run(_device, command):
        sent.append(command)
        return router_shell.CommandResult(command=command, exit_status=0, stdout="ok", stderr="")

    monkeypatch.setattr(router_shell, "run", _run)
    await router_shell.run_quick(SimpleNamespace(id=4), "ota_trial_on")
    assert firmware.trial_manifest_url() in sent[0]
    assert "@TRIAL_URL@" not in sent[0]


def test_trial_commands_are_kept_off_fleet_runs():
    assert {"ota_trial_on", "ota_trial_off"} <= router_shell.ONE_ROUTER_ONLY
    api = Path("api/routes/fleet_api.py").read_text(encoding="utf-8")
    assert "router_shell.ONE_ROUTER_ONLY" in api


def test_diag_script_is_valid_sh():
    script = Path("core/services/router_diag.sh")
    subprocess.run(["sh", "-n", str(script)], check=True)  # noqa: S603, S607
