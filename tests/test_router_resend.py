"""The fleet card's "send the link again": the account activation would pick."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.services import activation, router_shell


class _Session:
    def __init__(self) -> None:
        self.added: list = []

    def add(self, obj) -> None:
        self.added.append(obj)


def _account(name: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(
        username=name, status=status, subscription_url=f"https://sub.example/api/sub/{name}"
    )


@pytest.mark.asyncio
async def test_a_live_account_wins_over_an_expired_manual_one(monkeypatch):
    sent: list[str] = []

    async def accounts(_device):
        return [_account("manual", "EXPIRED"), _account("tg7_mac", "ACTIVE")]

    async def deliver(_device, url):
        sent.append(url)
        return "OK"

    monkeypatch.setattr(activation, "_router_accounts", accounts)
    monkeypatch.setattr(activation, "deliver_subscription", deliver)
    device = SimpleNamespace(id=1, mac="D4:0D:AB:28:3B:80")
    session = _Session()

    name = await activation.resend_subscription(session, device=device)

    assert name == "tg7_mac"
    assert sent == ["https://sub.example/api/sub/tg7_mac"]
    assert any("заново" in getattr(e, "message", "") for e in session.added)


@pytest.mark.asyncio
async def test_no_account_is_a_plain_refusal(monkeypatch):
    async def accounts(_device):
        return []

    monkeypatch.setattr(activation, "_router_accounts", accounts)
    with pytest.raises(activation.ActivationError, match="сначала активируйте"):
        await activation.resend_subscription(_Session(), device=SimpleNamespace(id=1, mac="AA"))


def test_support_buttons_come_first_and_diagnostics_is_plain_sh():
    names = list(router_shell.QUICK_COMMANDS)
    assert names[0] == "diag"
    assert "passwall" not in router_shell.DIAG_SCRIPT
    assert router_shell.DIAG_SCRIPT.startswith("#!/bin/sh")
