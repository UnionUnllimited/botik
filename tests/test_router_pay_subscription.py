"""Renewal pays for the subscription it is asked about.

The router's page extends that router's own record, an expired one too, and
a router given access by hand offers no payment. The mini app renews a term
that has already run out instead of telling the client it does not exist.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from api.routes import catalog_api, router_pay
from core.enums import SubscriptionStatus
from core.models import Device, Plan, Subscription, SubscriptionEvent, User
from core.models.base import Base
from core.services import subscriptions as subscription_service

MAC = "D4:0D:AB:28:3B:80"
TOKEN = "C35fE2RsbPYTCVw3"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs) -> str:
    return "JSON"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def _world():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(
                sync,
                tables=[
                    User.__table__,
                    Plan.__table__,
                    Device.__table__,
                    Subscription.__table__,
                    SubscriptionEvent.__table__,
                ],
            )
        )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _plan() -> Plan:
    return Plan(
        slug="m1",
        title="30 дней",
        months=1,
        extra_days=0,
        price=Decimal("300.00"),
        is_active=True,
    )


def _expired(user_id: int, **extra) -> Subscription:
    ended = _now() - dt.timedelta(days=3)
    return Subscription(
        user_id=user_id,
        status=SubscriptionStatus.EXPIRED,
        started_at=ended - dt.timedelta(days=30),
        expires_at=ended,
        grace_until=ended,
        **extra,
    )


class _Limiter:
    async def hit(self, *_args, **_kwargs):
        return True, 0

    async def reset(self, *_args, **_kwargs):
        return None


def _panel(monkeypatch, *, expire_at: str | None = None) -> None:
    expire_at = expire_at or (_now() + dt.timedelta(days=200)).isoformat()
    account = SimpleNamespace(
        username=f"tg7_{MAC.replace(':', '').lower()}",
        short_uuid=TOKEN,
        subscription_url=f"https://sub.example/api/sub/{TOKEN}",
        expire_at=expire_at,
    )

    class _Client:
        async def users(self):
            return [account]

    monkeypatch.setattr(router_pay, "RateLimiter", _Limiter)
    monkeypatch.setattr(router_pay.remnawave, "client", _Client)
    monkeypatch.setattr(router_pay, "pick_router_accounts", lambda accounts, _mac: accounts)


def _renewals(monkeypatch) -> list[dict]:
    """Records what the invoice would extend instead of calling PLATEGA."""
    calls: list[dict] = []

    async def fake_start(session, *, user, plan, subscription):
        calls.append({"user": user.id, "plan": plan.id, "subscription": subscription.id})
        return {"ok": True, "pay_url": "https://pay.example/x"}

    monkeypatch.setattr(router_pay.catalog_api, "start_renewal", fake_start)
    return calls


@pytest.mark.asyncio
async def test_renewable_includes_a_term_that_ran_out():
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="lapsed")
            session.add(user)
            await session.flush()
            old = _expired(user.id)
            burned = Subscription(
                user_id=user.id,
                status=SubscriptionStatus.EXPIRED,
                cancelled_at=_now(),
            )
            session.add_all([old, burned])
            await session.commit()

            assert await subscription_service.get_current(session, user.id) is None
            found = await subscription_service.get_renewable(session, user.id)

        assert found is not None and found.id == old.id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_mini_app_renews_an_expired_subscription(monkeypatch):
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="lapsed")
            month = _plan()
            session.add_all([user, month])
            await session.flush()
            old = _expired(user.id)
            session.add(old)
            await session.commit()

            seen = {}

            async def fake_start(session, *, user, plan, subscription):
                seen["subscription"] = subscription.id
                return {"ok": True, "pay_url": "https://pay.example/x"}

            monkeypatch.setattr(catalog_api, "start_renewal", fake_start)
            answer = await catalog_api.renew_start(payload={"tg_id": 7, "plan_id": month.id}, session=session)

        assert answer["ok"] is True
        assert seen["subscription"] == old.id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_router_renews_its_own_expired_subscription(monkeypatch):
    """The owner's other, live subscription must not take the payment."""
    _panel(monkeypatch)
    calls = _renewals(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="two routers")
            month = _plan()
            session.add_all([user, month])
            await session.flush()
            this = Device(mac=MAC, user_id=user.id)
            other = Device(mac="D4:0D:AB:28:3B:81", user_id=user.id)
            session.add_all([this, other])
            await session.flush()
            mine = _expired(user.id, device_id=this.id)
            live = Subscription(
                user_id=user.id,
                device_id=other.id,
                status=SubscriptionStatus.ACTIVE,
                started_at=_now(),
                expires_at=_now() + dt.timedelta(days=200),
            )
            session.add_all([mine, live])
            await session.commit()

            state = await router_pay.pay_state({"mac": MAC, "token": TOKEN}, session=session)
            answer = await router_pay.pay_start(
                {"mac": MAC, "token": TOKEN, "plan_id": month.id}, session=session
            )

        assert state["ok"] is True and state["manual"] is False
        assert state["plans"], "a router with its own subscription is offered plans"
        assert answer["ok"] is True
        assert calls == [{"user": user.id, "plan": month.id, "subscription": mine.id}]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_router_activated_by_hand_offers_no_payment(monkeypatch):
    _panel(monkeypatch)
    calls = _renewals(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="manual")
            month = _plan()
            session.add_all([user, month])
            await session.flush()
            session.add(Device(mac=MAC, user_id=user.id))
            await session.commit()

            state = await router_pay.pay_state({"mac": MAC, "token": TOKEN}, session=session)
            answer = await router_pay.pay_start(
                {"mac": MAC, "token": TOKEN, "plan_id": month.id}, session=session
            )

        assert state["ok"] is True and state["manual"] is True
        assert state["plans"] == []
        assert state["subscription"]["left"] >= 199
        assert answer == {"ok": False, "error": router_pay.PAID_ERROR}
        assert calls == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_wrong_token_is_refused(monkeypatch):
    _panel(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            session.add(Device(mac=MAC))
            await session.commit()
            answer = await router_pay.pay_state({"mac": MAC, "token": "nope"}, session=session)
        assert answer == {"ok": False, "error": "forbidden"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_router_activated_from_the_card_offers_no_payment(monkeypatch):
    """The card's "Activate" takes the router's lapsed client record over."""
    _panel(monkeypatch)
    calls = _renewals(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="bought in august")
            month = _plan()
            session.add_all([user, month])
            await session.flush()
            device = Device(mac=MAC, user_id=user.id)
            session.add(device)
            await session.flush()
            lapsed = _expired(user.id, device_id=device.id, plan_id=month.id, source="order")
            session.add(lapsed)
            await session.flush()

            await subscription_service.grant_manual(
                session, user_id=user.id, device_id=device.id, days=30, take_over=True
            )
            await session.commit()

            state = await router_pay.pay_state({"mac": MAC, "token": TOKEN}, session=session)
            answer = await router_pay.pay_start(
                {"mac": MAC, "token": TOKEN, "plan_id": month.id}, session=session
            )

        assert lapsed.source == subscription_service.MANUAL_SOURCE
        assert state["manual"] is True and state["plans"] == []
        assert answer == {"ok": False, "error": router_pay.PAID_ERROR}
        assert calls == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_extending_by_hand_keeps_the_client_record(monkeypatch):
    """Bonus days from the card must not take the client's payment away."""
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(tg_id=7, username="compensated")
            session.add(user)
            await session.flush()
            device = Device(mac=MAC, user_id=user.id)
            session.add(device)
            await session.flush()
            paid = _expired(user.id, device_id=device.id, source="order")
            session.add(paid)
            await session.flush()

            await subscription_service.grant_manual(session, user_id=user.id, device_id=device.id, days=7)

        assert paid.source == "order"
    finally:
        await engine.dispose()


def test_a_paid_renewal_makes_a_manual_term_the_clients():
    subscription = _expired(1, source=subscription_service.MANUAL_SOURCE)

    subscription_service.extend(subscription, plan=_plan(), payment_id=42)

    assert subscription.source == "subscription"
    assert subscription.status is SubscriptionStatus.ACTIVE


@pytest.mark.asyncio
async def test_router_sold_without_any_account_pays_from_its_page(monkeypatch):
    """Avito or in person: no owner, no record, the term ran out."""
    _panel(monkeypatch, expire_at=(_now() - dt.timedelta(days=2)).isoformat())
    calls = _renewals(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            month = _plan()
            session.add(month)
            device = Device(mac=MAC)
            session.add(device)
            await session.commit()

            state = await router_pay.pay_state({"mac": MAC, "token": TOKEN}, session=session)
            answer = await router_pay.pay_start(
                {"mac": MAC, "token": TOKEN, "plan_id": month.id}, session=session
            )
            await session.commit()
            await session.refresh(device)
            adopted = await subscription_service.device_subscription(session, device.id)
            owner = await session.get(User, device.user_id)

        assert state["manual"] is False and state["plans"]
        assert state["subscription"]["status"] == str(SubscriptionStatus.EXPIRED)
        assert answer["ok"] is True
        assert adopted is not None and adopted.status is SubscriptionStatus.EXPIRED
        assert owner is not None and owner.tg_id is None
        assert calls == [{"user": owner.id, "plan": month.id, "subscription": adopted.id}]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_term_given_by_hand_is_renewable_in_its_last_week(monkeypatch):
    _panel(monkeypatch)
    calls = _renewals(monkeypatch)
    engine, factory = await _world()
    try:
        async with factory() as session:
            user = User(email="avito@example.com")
            month = _plan()
            session.add_all([user, month])
            await session.flush()
            device = Device(mac=MAC, user_id=user.id)
            session.add(device)
            await session.flush()
            ending = Subscription(
                user_id=user.id,
                device_id=device.id,
                status=SubscriptionStatus.ACTIVE,
                started_at=_now() - dt.timedelta(days=27),
                expires_at=_now() + dt.timedelta(days=3),
                source=subscription_service.MANUAL_SOURCE,
            )
            session.add(ending)
            await session.commit()

            state = await router_pay.pay_state({"mac": MAC, "token": TOKEN}, session=session)
            answer = await router_pay.pay_start(
                {"mac": MAC, "token": TOKEN, "plan_id": month.id}, session=session
            )

        assert state["manual"] is False and state["plans"]
        assert answer["ok"] is True
        assert calls == [{"user": user.id, "plan": month.id, "subscription": ending.id}]
    finally:
        await engine.dispose()
