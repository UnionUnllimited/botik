"""Renewal straight from the router's own page.

When the subscription runs out, the router turns its VPN off, and Telegram
may well be blocked for the client too: the panel cannot send him to the
bot to pay. It asks us instead, gets a PLATEGA link and opens it in the
browser (and as a QR code for the phone).

The router proves who it is with its subscription link. The token in the
path is the panel account's shortUuid: only the panel and that router know
it. The MAC alone is printed on the box and is not enough.

The invoice extends this router's own subscription, an expired one too:
the client of a router that is off pays for that router, not for whichever
of his terms is longer. A router activated by hand from the fleet card
(a service or replacement router, one sold outside the shop) has no
subscription of ours or a manual one: its term is the operator's business,
and the page offers no payment for it.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_session, get_transaction
from api.routes import catalog_api
from core.dates import days_left
from core.enums import SubscriptionStatus
from core.models import Device, Plan, Subscription, User
from core.redis_client import RateLimiter
from core.security import normalize_mac
from core.services import remnawave
from core.services import subscriptions as subscription_service
from core.services.activation import panel_expiry_of, pick_router_accounts

log = structlog.get_logger("api.router_pay")

router = APIRouter(prefix="/api/v1/router-pay", tags=["router-pay"], include_in_schema=False)

REQUESTS_PER_10_MIN = 20
"""A person picks a plan and presses pay a few times; more than this from
one router is a script."""

BAD_TOKENS_PER_HOUR = 10
"""Wrong tokens for one MAC: enough for a router whose link was just
replaced, far too few to guess a shortUuid."""


MANUAL_ERROR = (
    "Этот роутер подключён вручную, оплачивать его не нужно. Если срок закончился, напишите в поддержку."
)


class _DeniedError(Exception):
    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def _token(raw: str) -> str:
    """The token from whatever the router sends: the whole link or its tail."""
    value = (raw or "").strip().split("?", 1)[0].rstrip("/")
    return value.rsplit("/", 1)[-1][:128]


@dataclass
class _Caller:
    device: Device
    account: remnawave.RemnaUser
    """The panel account whose link the router holds."""


async def _verify(session: AsyncSession, payload: dict) -> _Caller:
    mac = normalize_mac(str(payload.get("mac", "")))
    token = _token(str(payload.get("token", "")))
    if not mac or not token:
        raise _DeniedError("bad_request")

    limiter = RateLimiter()
    allowed, _ = await limiter.hit(f"router-pay:{mac}", limit=REQUESTS_PER_10_MIN, window_sec=600)
    if not allowed:
        raise _DeniedError("Слишком много запросов. Подождите несколько минут.")
    bad_bucket = f"router-pay-bad:{mac}"
    allowed, _ = await limiter.hit(bad_bucket, limit=BAD_TOKENS_PER_HOUR, window_sec=3600)
    if not allowed:
        raise _DeniedError("Слишком много запросов. Подождите час или напишите в поддержку.")

    device = await session.scalar(select(Device).where(Device.mac == mac))
    if device is None:
        raise _DeniedError("forbidden")

    # The router's panel accounts are found by the MAC at the end of the
    # name (tg<id>_<mac>, id<user>_<mac> or the bare MAC of a manual
    # activation), the same way activation finds them. Any of them may be
    # the one whose link the router got.
    for account in pick_router_accounts(await remnawave.client().users(), device.mac):
        for known in (account.short_uuid, account.subscription_url):
            mine = _token(known or "")
            if mine and hmac.compare_digest(mine, token):
                # A good token resets the counter of bad ones.
                await limiter.reset(bad_bucket)
                return _Caller(device=device, account=account)
    log.warning("router_pay.token_mismatch", mac=mac)
    raise _DeniedError("forbidden")


async def _own_subscription(session: AsyncSession, device: Device) -> Subscription | None:
    """This router's subscription record, live or the last that ran out."""
    subscription = await subscription_service.device_subscription(session, device.id)
    if subscription is None or subscription.status is SubscriptionStatus.CANCELLED:
        return None
    if subscription.cancelled_at is not None:
        # Paid but burned unactivated: there is no term to continue.
        return None
    if subscription.source == subscription_service.MANUAL_SOURCE:
        # Activated by hand from the fleet card: the operator's term.
        return None
    return subscription


def _manual_state(caller: _Caller) -> dict:
    """A router given access by hand: its term from the panel, nothing to pay."""
    until = panel_expiry_of(caller.account)
    return {
        "ok": True,
        "manual": True,
        "subscription": {
            "status": "manual",
            "until": until.isoformat() if until else None,
            "since": None,
            "left": days_left(until) if until else None,
        },
        "plans": [],
    }


@router.post("/state")
async def pay_state(payload: dict, session: AsyncSession = Depends(get_session)) -> dict:
    """The term and the plans to offer on the router's page."""
    try:
        caller = await _verify(session, payload)
    except _DeniedError as denied:
        return {"ok": False, "error": denied.error}
    subscription = await _own_subscription(session, caller.device)
    if subscription is None:
        return _manual_state(caller)
    return {
        "ok": True,
        "manual": False,
        "subscription": catalog_api.subscription_payload(subscription),
        "plans": await catalog_api.plans_on_sale(session),
    }


@router.post("/start")
async def pay_start(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """A PLATEGA link for the chosen plan (an unpaid one is reused)."""
    try:
        caller = await _verify(session, payload)
    except _DeniedError as denied:
        return {"ok": False, "error": denied.error}
    subscription = await _own_subscription(session, caller.device)
    if subscription is None:
        return {"ok": False, "error": MANUAL_ERROR}
    user = await session.get(User, subscription.user_id)
    if user is None:
        return {"ok": False, "error": "Подписка роутера без владельца. Напишите в поддержку."}

    plan_id = payload.get("plan_id")
    plan = await session.get(Plan, int(plan_id)) if str(plan_id or "").isdigit() else None
    if plan is None or not plan.is_active:
        return {"ok": False, "error": "Этот срок больше не продаётся."}

    result = await catalog_api.start_renewal(session, user=user, plan=plan, subscription=subscription)
    log.info(
        "router_pay.start",
        mac=caller.device.mac,
        subscription_id=subscription.id,
        ok=result.get("ok"),
    )
    return result
