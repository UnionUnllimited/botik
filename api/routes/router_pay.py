"""Renewal straight from the router's own page.

When the subscription runs out, the router turns its VPN off, and Telegram
may well be blocked for the client too: the panel cannot send him to the
bot to pay. It asks us instead, gets a PLATEGA link and opens it in the
browser (and as a QR code for the phone).

The router proves who it is with its subscription link. The token in the
path is the panel account's shortUuid: only the panel and that router know
it. The MAC alone is printed on the box and is not enough.

Payment and crediting are the same as for the mini app: `renew_start`
creates (or reuses) the invoice, the PLATEGA webhook extends the term and
the panel, and the router sees the new term on its next subscription fetch.
"""

from __future__ import annotations

import hmac

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_session, get_transaction
from api.routes import catalog_api
from core.models import Device, User
from core.redis_client import RateLimiter
from core.security import normalize_mac
from core.services import remnawave
from core.services.activation import pick_router_accounts

log = structlog.get_logger("api.router_pay")

router = APIRouter(prefix="/api/v1/router-pay", tags=["router-pay"], include_in_schema=False)

REQUESTS_PER_10_MIN = 20
"""A person picks a plan and presses pay a few times; more than this from
one router is a script."""

BAD_TOKENS_PER_HOUR = 10
"""Wrong tokens for one MAC: enough for a router whose link was just
replaced, far too few to guess a shortUuid."""


class _Denied(Exception):
    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _token(raw: str) -> str:
    """The token from whatever the router sends: the whole link or its tail."""
    value = (raw or "").strip().split("?", 1)[0].rstrip("/")
    return value.rsplit("/", 1)[-1][:128]


async def _router_user(session: AsyncSession, payload: dict) -> User:
    mac = normalize_mac(str(payload.get("mac", "")))
    token = _token(str(payload.get("token", "")))
    if not mac or not token:
        raise _Denied("bad_request")

    limiter = RateLimiter()
    allowed, _ = await limiter.hit(f"router-pay:{mac}", limit=REQUESTS_PER_10_MIN, window_sec=600)
    if not allowed:
        raise _Denied("Слишком много запросов. Подождите несколько минут.")
    bad_bucket = f"router-pay-bad:{mac}"
    allowed, _ = await limiter.hit(bad_bucket, limit=BAD_TOKENS_PER_HOUR, window_sec=3600)
    if not allowed:
        raise _Denied("Слишком много запросов. Подождите час или напишите в поддержку.")

    device = await session.scalar(select(Device).where(Device.mac == mac))
    if device is None or device.user_id is None:
        raise _Denied("Роутер ещё не привязан к покупателю. Напишите в поддержку.")

    # The router's panel accounts are found by the MAC at the end of the
    # name (tg<id>_<mac>, id<user>_<mac> or the bare MAC of a manual
    # activation), the same way activation finds them. Any of them may be
    # the one whose link the router got.
    accounts = pick_router_accounts(await remnawave.client().users(), device.mac)
    tokens = [_token(t) for a in accounts for t in (a.short_uuid, a.subscription_url)]
    if not any(t and hmac.compare_digest(t, token) for t in tokens):
        log.warning("router_pay.token_mismatch", mac=mac, accounts=len(accounts))
        raise _Denied("forbidden")
    # A good token resets the counter of bad ones.
    await limiter.reset(bad_bucket)

    user = await session.get(User, device.user_id)
    if user is None or not user.tg_id:
        raise _Denied("Роутер ещё не привязан к покупателю. Напишите в поддержку.")
    return user


@router.post("/state")
async def pay_state(payload: dict, session: AsyncSession = Depends(get_session)) -> dict:
    """The term and the plans to offer on the router's page."""
    try:
        user = await _router_user(session, payload)
    except _Denied as denied:
        return {"ok": False, "error": denied.error}
    state = await catalog_api.renew_state(tg_id=user.tg_id, session=session)
    return {"ok": True, "subscription": state["subscription"], "plans": state["plans"]}


@router.post("/start")
async def pay_start(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """A PLATEGA link for the chosen plan (an unpaid one is reused)."""
    try:
        user = await _router_user(session, payload)
    except _Denied as denied:
        return {"ok": False, "error": denied.error}
    result = await catalog_api.renew_start(
        payload={"tg_id": user.tg_id, "plan_id": payload.get("plan_id")}, session=session
    )
    log.info("router_pay.start", tg_id=user.tg_id, ok=result.get("ok"))
    return result
