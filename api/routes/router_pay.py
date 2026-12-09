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
of his terms is longer. No Telegram is needed anywhere: a router sold on
Avito or in person is renewed from its own page, and a router with no
record of ours (or no owner at all) gets one when its client first pays.

A term the operator gave by hand from the fleet card counts as paid: the
page shows it and offers no payment until its last week.
"""

from __future__ import annotations

import datetime as dt
import hmac
from dataclasses import dataclass

import structlog
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_session, get_transaction
from api.routes import catalog_api
from core.dates import days_left, ensure_utc, utcnow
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


RENEW_WINDOW = dt.timedelta(days=7)
"""How long before the end of a term given by hand the page offers renewal."""

PAID_ERROR = "Подписка уже оплачена. Продлить её можно будет здесь же за неделю до конца срока."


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
    return subscription


def _term_end(caller: _Caller, subscription: Subscription | None) -> dt.datetime | None:
    if subscription is not None:
        return subscription.expires_at
    return panel_expiry_of(caller.account)


def _operator_term_running(caller: _Caller, subscription: Subscription | None) -> bool:
    """A term the operator gave by hand that is not near its end yet.

    Such a router counts as paid: its page shows the term and no payment.
    In the last days, and after the end, the client renews right there:
    a router sold on Avito or in person has no bot to pay in.
    """
    if subscription is not None and subscription.source != subscription_service.MANUAL_SOURCE:
        return False
    until = _term_end(caller, subscription)
    return until is not None and ensure_utc(until) - utcnow() > RENEW_WINDOW


def _operator_state(caller: _Caller, subscription: Subscription | None) -> dict:
    until = _term_end(caller, subscription)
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


def _panel_term_payload(caller: _Caller) -> dict:
    """The term of a router with no record of ours, as the panel has it."""
    until = panel_expiry_of(caller.account)
    running = until is not None and ensure_utc(until) > utcnow()
    return {
        "status": str(SubscriptionStatus.ACTIVE if running else SubscriptionStatus.EXPIRED),
        "until": until.isoformat() if until else None,
        "since": None,
        "left": days_left(until) if until else None,
    }


async def _adopt(session: AsyncSession, caller: _Caller) -> Subscription:
    """A subscription record for a router that has none, so it can be paid for.

    Routers activated by hand before the fleet card kept records, or sold
    without any account (Avito, in person), have only the panel term. The
    record takes that term and the router's owner; a router with no owner
    gets one of its own, with no Telegram: the router's page is its channel.
    """
    device = caller.device
    user = await session.get(User, device.user_id) if device.user_id else None
    if user is None:
        user = User(full_name=f"Роутер {device.mac}", start_payload="router-page")
        session.add(user)
        await session.flush()
        device.user_id = user.id
    until = panel_expiry_of(caller.account) or utcnow()
    running = ensure_utc(until) > utcnow()
    subscription = Subscription(
        user_id=user.id,
        device_id=device.id,
        status=SubscriptionStatus.ACTIVE if running else SubscriptionStatus.EXPIRED,
        started_at=utcnow(),
        expires_at=until,
        grace_until=until,
        source=subscription_service.MANUAL_SOURCE,
    )
    session.add(subscription)
    await session.flush()
    log.info("router_pay.adopted", mac=device.mac, subscription_id=subscription.id, user_id=user.id)
    return subscription


@router.post("/state")
async def pay_state(payload: dict, session: AsyncSession = Depends(get_session)) -> dict:
    """The term and the plans to offer on the router's page."""
    try:
        caller = await _verify(session, payload)
    except _DeniedError as denied:
        return {"ok": False, "error": denied.error}
    subscription = await _own_subscription(session, caller.device)
    if _operator_term_running(caller, subscription):
        return _operator_state(caller, subscription)
    return {
        "ok": True,
        "manual": False,
        "subscription": (
            catalog_api.subscription_payload(subscription)
            if subscription is not None
            else _panel_term_payload(caller)
        ),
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
    if _operator_term_running(caller, subscription):
        return {"ok": False, "error": PAID_ERROR}

    plan_id = payload.get("plan_id")
    plan = await session.get(Plan, int(plan_id)) if str(plan_id or "").isdigit() else None
    if plan is None or not plan.is_active:
        return {"ok": False, "error": "Этот срок больше не продаётся."}

    if subscription is None:
        subscription = await _adopt(session, caller)
    user = await session.get(User, subscription.user_id)
    if user is None:
        return {"ok": False, "error": "Подписка роутера без владельца. Напишите в поддержку."}

    result = await catalog_api.start_renewal(session, user=user, plan=plan, subscription=subscription)
    log.info(
        "router_pay.start",
        mac=caller.device.mac,
        subscription_id=subscription.id,
        ok=result.get("ok"),
    )
    return result
