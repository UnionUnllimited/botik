"""Support opens the router's own panel: the token rides in a cookie."""

from __future__ import annotations

import httpx
import pytest

from api.routes import panel_proxy
from core.services import panel_ticket


class _Request:
    method = "GET"

    def __init__(self, headers: dict) -> None:
        self.query_params: dict = {}
        self.headers = headers
        self.cookies = {panel_ticket.COOKIE: "x"}

    async def body(self) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_the_support_token_goes_to_the_router_and_not_from_the_browser(monkeypatch):
    seen: dict = {}

    async def load(_cookie):
        return panel_ticket.PanelTarget(device_id=4, port=20003, mac="D4", support="tok-from-ssh")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, text="ok", headers={"content-type": "text/html"})

    real_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("verify", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(panel_ticket, "load", load)
    monkeypatch.setattr(panel_proxy.httpx, "AsyncClient", client)

    # A browser trying to forge the cookie does not get it through.
    response = await panel_proxy._proxy(
        _Request({"cookie": "ATLSESS=abc; TITANSUP=forged"}), "/cgi-bin/panel"
    )

    assert response.status_code == 200
    assert seen.get("cookie") == "ATLSESS=abc; TITANSUP=tok-from-ssh"


@pytest.mark.asyncio
async def test_without_a_token_nothing_is_added(monkeypatch):
    seen: dict = {}

    async def load(_cookie):
        return panel_ticket.PanelTarget(device_id=4, port=20003, mac="D4")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, text="ok")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(panel_ticket, "load", load)
    monkeypatch.setattr(
        panel_proxy.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), timeout=kw.get("timeout")),
    )

    await panel_proxy._proxy(_Request({"cookie": "TITANSUP=forged"}), "/cgi-bin/panel")

    assert "titansup" not in seen.get("cookie", "").lower()
