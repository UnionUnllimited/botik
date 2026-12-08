"""Подписки: создание после оплаты, продление, активация, истечение.

Ключевое правило: оплаченная подписка создаётся в статусе `pending` и не
тратит дни, пока клиент не активировал роутер. Продление активной подписки
прибавляется к текущей дате окончания, истёкшей — считается от сегодня.
"""

from __future__ import annotations

import datetime as dt

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session, selectinload

from core.config import settings
from core.dates import add_period, ensure_utc, utcnow
from core.enums import OrderItemType, SubscriptionEventType, SubscriptionStatus
from core.models import Order, OrderItem, Plan, Subscription, SubscriptionEvent

log = structlog.get_logger("services.subscriptions")

LIVE_STATUSES = (SubscriptionStatus.ACTIVE, SubscriptionStatus.GRACE)

MANUAL_SOURCE = "manual"
"""`source` of a term granted by hand from the fleet card: no payment on the router's page."""


def _record(
    subscription: Subscription,
    event: SubscriptionEventType,
    *,
    old_expires_at: dt.datetime | None,
    days_delta: int = 0,
    payment_id: int | None = None,
    admin_id: int | None = None,
    comment: str | None = None,
) -> SubscriptionEvent:
    entry = SubscriptionEvent(
        subscription=subscription,
        event=event,
        days_delta=days_delta,
        old_expires_at=old_expires_at,
        new_expires_at=subscription.expires_at,
        payment_id=payment_id,
        admin_id=admin_id,
        comment=comment,
    )
    # Кладём событие в сессию сами и коллекцию не трогаем.
    #
    # Раньше здесь стоял `subscription.events.append(entry)` под проверкой
    # «загружена ли коллекция» — и проверка врала. Конструктор через
    # `back_populates` помечает коллекцию как ожидающую дозаписи, после чего
    # она перестаёт числиться в `unloaded`, но в памяти её по-прежнему нет.
    # Явный `append` шёл за ней в базу синхронно, а в async-сессии это
    # `MissingGreenlet`: ручная активация отвечала пятисоткой.
    #
    # Просто убрать `append` нельзя: на каскад надежды нет — SQLAlchemy
    # предупреждает «not in session, add operation will not proceed»
    # и молча теряет запись истории. Сессию берём у самой подписки: она
    # в ней всегда, а обращение к ней не ходит в базу.
    session = object_session(subscription)
    if session is not None:
        session.add(entry)
    return entry


async def get_active(session: AsyncSession, user_id: int) -> Subscription | None:
    """Действующая подписка пользователя (включая grace-период)."""
    return await session.scalar(
        select(Subscription)
        .where(Subscription.user_id == user_id, Subscription.status.in_(LIVE_STATUSES))
        .order_by(Subscription.expires_at.desc().nulls_last())
        .limit(1)
        .options(selectinload(Subscription.plan), selectinload(Subscription.device))
    )


async def get_pending(
    session: AsyncSession, user_id: int, *, order_id: int | None = None
) -> Subscription | None:
    """Оплаченная, но ещё не активированная подписка.

    `order_id` — подписка именно этого заказа. У клиента, купившего два
    роутера, ожидающих подписки две, и сроки в них разные: взяв первую
    попавшуюся, мы дали бы годовой срок роутеру, купленному на месяц.
    Заказ известен не всегда, поэтому без него — по-прежнему самая старая.
    """
    query = select(Subscription).where(
        Subscription.user_id == user_id,
        Subscription.status == SubscriptionStatus.PENDING,
    )
    if order_id is not None:
        own = await session.scalar(
            query.where(Subscription.order_id == order_id)
            .order_by(Subscription.id.asc())
            .limit(1)
            .options(selectinload(Subscription.plan))
        )
        if own is not None:
            return own
    return await session.scalar(
        query.order_by(Subscription.id.asc()).limit(1).options(selectinload(Subscription.plan))
    )


async def get_for_device(session: AsyncSession, device_id: int) -> Subscription | None:
    """Подписка **этого** роутера. Одна подписка — один роутер.

    Именно так надо спрашивать везде, где речь про устройство: `get_current`
    отвечает про клиента, и у владельца двух роутеров отдаёт одну и ту же
    подписку обоим. Второй роутер от этого выглядит оплаченным, хотя доступа
    на нём нет.
    """
    return await session.scalar(
        select(Subscription)
        .where(Subscription.device_id == device_id, Subscription.status.in_(LIVE_STATUSES))
        .order_by(Subscription.expires_at.desc().nulls_last())
        .limit(1)
        .options(selectinload(Subscription.plan), selectinload(Subscription.device))
    )


async def device_subscription(session: AsyncSession, device_id: int) -> Subscription | None:
    """Запись подписки роутера — действующая, а если её нет, последняя.

    `get_for_device` отвечает «есть ли у роутера доступ» и смотрит только
    действующие. Для продления этого мало: у роутера с истёкшей записью
    ручная активация заводила вторую рядом с ней, и правило «одна подписка —
    один роутер» ломалось — отвязка и сброс на склад брали не ту запись.
    """
    live = await get_for_device(session, device_id)
    if live is not None:
        return live
    return await session.scalar(
        select(Subscription)
        .where(Subscription.device_id == device_id)
        .order_by(Subscription.expires_at.desc().nulls_last(), Subscription.id.desc())
        .limit(1)
    )


async def grant_manual(
    session: AsyncSession,
    *,
    user_id: int,
    device_id: int,
    days: int,
    now: dt.datetime | None = None,
    until: dt.datetime | None = None,
    source: str = MANUAL_SOURCE,
    comment: str | None = None,
    take_over: bool = False,
) -> Subscription:
    """Подписка ручной активации: срок без тарифа, привязанная к роутеру.

    Ручная активация заводит доступ в панели, и до сих пор этим всё
    и заканчивалось: в наших таблицах не появлялось ничего, и парк писал
    «подписка: нет» у роутера, который в эту секунду работает. Оператор видел
    противоречие и не мог понять, прошла активация или нет.

    Тарифа здесь нет и быть не может — роутер служебный, подменный или
    проданный вне сайта, — поэтому `plan_id` пуст, а срок ставится днями.
    Повторная активация того же роутера продлевает ту же запись, а не заводит
    вторую: одна подписка на роутер, и это правило не должен нарушать даже
    двойной клик.

    `until` — точный срок, который уже проставлен в панели. Считать его здесь
    заново по целым дням значит отстать от неё на часы: `days` отбрасывает
    остаток, и после каждого продления оператор видел один срок, а доступ
    отключался по другому.

    `source` и `comment` — для записи, заведённой не кнопкой: срок,
    подхваченный из панели, в истории подписки не должен называться
    «ручной активацией на N дней» — её никто не нажимал.

    `take_over` — for the "Activate" button: the term is the operator's now,
    so an older record of the router (a client's lapsed one) is marked
    manual too, and the router's own page stops offering payment. Extending
    by hand (compensation, bonus days) leaves the record the client's.
    """
    moment = now or utcnow()
    # Истёкшая запись того же роутера продлевается, а не обрастает второй.
    subscription = await device_subscription(session, device_id)
    old_expires_at = subscription.expires_at if subscription else None

    if subscription is None:
        subscription = Subscription(
            user_id=user_id,
            device_id=device_id,
            status=SubscriptionStatus.ACTIVE,
            started_at=moment,
            source=source,
        )
        session.add(subscription)

    subscription.user_id = user_id
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.started_at = subscription.started_at or moment
    if take_over:
        subscription.source = source
    subscription.expires_at = until or moment + dt.timedelta(days=days)
    subscription.grace_until = subscription.expires_at + dt.timedelta(
        days=settings.subscription.grace_days
    )
    subscription.pending_expires_at = None
    subscription.last_reminder_day = None
    subscription.cancelled_at = None

    await session.flush()
    _record(
        subscription,
        SubscriptionEventType.ACTIVATED,
        old_expires_at=old_expires_at,
        days_delta=days,
        comment=comment or f"Ручная активация на {days} дн.",
    )
    log.info(
        "subscription.granted_manually",
        subscription_id=subscription.id,
        device_id=device_id,
        days=days,
    )
    return subscription


async def release_device(session: AsyncSession, device_id: int) -> str:
    """Снимает подписку с роутера. Возвращает, что с ней стало.

    Зовётся всюду, где роутер перестаёт быть клиентским: отвязка, сброс
    на склад. Раньше это делал только сброс, и отвязка оставляла подписку
    висеть на роутере без владельца — в парке он показывался «активна», хотя
    клиента у него нет, а настоящий роутер того же клиента писал «нет».
    Одна подписка — один роутер, и роутер этот должен быть чьим-то.

    Оплаченная возвращается в ожидание активации: клиент за неё заплатил,
    и сжигать её вместе с железом нельзя — срок пойдёт заново на следующем
    роутере. Ручная (без тарифа) отменяется: активировать её потом нечем,
    и висеть в ожидании она будет вечно.
    """
    subscription = await session.scalar(
        select(Subscription).where(Subscription.device_id == device_id)
    )
    if subscription is None:
        return ""

    subscription.device_id = None
    subscription.started_at = None
    subscription.expires_at = None
    subscription.grace_until = None
    subscription.last_reminder_day = None

    if subscription.plan_id is None:
        subscription.status = SubscriptionStatus.CANCELLED
        subscription.cancelled_at = utcnow()
        subscription.pending_expires_at = None
        outcome = "cancelled"
    else:
        subscription.status = SubscriptionStatus.PENDING
        subscription.pending_expires_at = utcnow() + dt.timedelta(
            days=settings.subscription.activation_deadline_days
        )
        outcome = "pending"

    log.info("subscription.released", subscription_id=subscription.id, device_id=device_id, outcome=outcome)
    return outcome


async def get_current(session: AsyncSession, user_id: int) -> Subscription | None:
    """Что показывать клиенту: сначала действующая, иначе ожидающая активации."""
    return await get_active(session, user_id) or await get_pending(session, user_id)


async def get_renewable(session: AsyncSession, user_id: int) -> Subscription | None:
    """What a renewal invoice extends: the current one, else the last that ran out.

    Only a term that really ran: a paid subscription that burned unactivated
    has no term to continue, and a cancelled one is not ours to revive.
    """
    current = await get_current(session, user_id)
    if current is not None:
        return current
    return await session.scalar(
        select(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.status == SubscriptionStatus.EXPIRED,
            Subscription.expires_at.is_not(None),
            Subscription.cancelled_at.is_(None),
        )
        .order_by(Subscription.expires_at.desc(), Subscription.id.desc())
        .limit(1)
        .options(selectinload(Subscription.plan))
    )


async def create_pending(
    session: AsyncSession,
    *,
    user_id: int,
    plan: Plan,
    order_id: int | None = None,
    payment_id: int | None = None,
    source: str = "order",
    now: dt.datetime | None = None,
) -> Subscription:
    """Подписка оплачена — ждёт активации роутера, срок ещё не идёт."""
    moment = now or utcnow()
    subscription = Subscription(
        user_id=user_id,
        plan_id=plan.id,
        order_id=order_id,
        status=SubscriptionStatus.PENDING,
        pending_expires_at=moment + dt.timedelta(days=settings.subscription.activation_deadline_days),
        source=source,
    )
    session.add(subscription)
    _record(
        subscription,
        SubscriptionEventType.CREATED,
        old_expires_at=None,
        payment_id=payment_id,
        comment=f"Тариф {plan.title}",
    )
    log.info("subscription.created_pending", user_id=user_id, plan_id=plan.id, order_id=order_id)
    return subscription


async def ensure_for_order(
    session: AsyncSession, order: Order, *, source: str = "manual"
) -> Subscription | None:
    """Заводит подписку заказу, за который заплатили мимо провайдера.

    Оператор ставит «Оплачен» руками, когда деньги пришли переводом, наличными
    курьеру или картой в чате. Платежа у нас при этом нет, а подписку заводит
    как раз проведение платежа — и её не появлялось вовсе. Роутер приезжал,
    клиент нажимал «Активировать» и читал «Нет оплаченной подписки», хотя
    заплатил всё до копейки. Разбирать это приходилось руками, по одному.

    Возвращает заведённую подписку или `None`, если заводить нечего: подписка
    у заказа уже есть, тарифа в заказе нет или заказ ничей.
    """
    if order.user_id is None:
        return None

    existing = await session.scalar(
        select(Subscription).where(Subscription.order_id == order.id).limit(1)
    )
    if existing is not None:
        return None

    plan_id = await session.scalar(
        select(OrderItem.plan_id)
        .where(
            OrderItem.order_id == order.id,
            OrderItem.item_type == OrderItemType.PLAN,
            OrderItem.plan_id.is_not(None),
        )
        .order_by(OrderItem.id.asc())
        .limit(1)
    )
    if plan_id is None:
        # Заказ без тарифа — например, доплата или один роутер к уже
        # работающей подписке. Заводить нечего.
        return None

    plan = await session.get(Plan, plan_id)
    if plan is None:
        return None

    subscription = await create_pending(
        session,
        user_id=order.user_id,
        plan=plan,
        order_id=order.id,
        source=source,
    )
    await session.flush()
    log.info(
        "subscription.created_for_manual_payment",
        order_id=order.id,
        subscription_id=subscription.id,
        plan_id=plan.id,
    )
    return subscription


def activate(
    subscription: Subscription,
    *,
    plan: Plan,
    device_id: int | None = None,
    now: dt.datetime | None = None,
) -> Subscription:
    """Старт отсчёта в момент активации устройства."""
    moment = now or utcnow()
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.started_at = moment
    subscription.expires_at = plan.apply_to(moment)
    subscription.grace_until = subscription.expires_at + dt.timedelta(days=settings.subscription.grace_days)
    subscription.pending_expires_at = None
    subscription.last_reminder_day = None
    if device_id is not None:
        subscription.device_id = device_id
    _record(
        subscription,
        SubscriptionEventType.ACTIVATED,
        old_expires_at=None,
        comment=f"Активация, тариф {plan.title}",
    )
    log.info(
        "subscription.activated",
        subscription_id=subscription.id,
        device_id=device_id,
        expires_at=subscription.expires_at.isoformat() if subscription.expires_at else None,
    )
    return subscription


def extend(
    subscription: Subscription,
    *,
    plan: Plan,
    payment_id: int | None = None,
    admin_id: int | None = None,
    now: dt.datetime | None = None,
) -> Subscription:
    """Продление: к текущей дате окончания, если она в будущем, иначе от сегодня."""
    moment = now or utcnow()
    old_expires_at = subscription.expires_at

    if subscription.status is SubscriptionStatus.PENDING:
        # Срок ещё не пошёл, и прибавить оплаченные дни некуда: при активации
        # он считается по тарифу самой подписки. Отодвигаем только предел,
        # до которого роутер можно включить, — и зовём человека, потому что
        # деньги за этот период взяты, а дни клиент не получит.
        #
        # Счёт на такое продление больше не выдаётся (см. `renew_start`),
        # так что сюда попадает только оплата счёта, выставленного раньше.
        subscription.pending_expires_at = max(
            subscription.pending_expires_at or moment,
            moment + dt.timedelta(days=settings.subscription.activation_deadline_days),
        )
        _record(
            subscription,
            SubscriptionEventType.EXTENDED,
            old_expires_at=old_expires_at,
            payment_id=payment_id,
            admin_id=admin_id,
            comment=f"Оплачен период {plan.title} до активации — дни не начислены",
        )
        log.warning(
            "subscription.paid_before_activation",
            subscription_id=subscription.id,
            payment_id=payment_id,
            plan=plan.title,
        )
        return subscription

    base = ensure_utc(old_expires_at) if old_expires_at and ensure_utc(old_expires_at) > moment else moment
    if payment_id is not None and subscription.source == MANUAL_SOURCE:
        # The client paid for this term himself: it is his now, and the
        # router's page offers renewal again.
        subscription.source = "subscription"
    subscription.expires_at = plan.apply_to(base)
    subscription.grace_until = subscription.expires_at + dt.timedelta(days=settings.subscription.grace_days)
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.started_at = subscription.started_at or moment
    subscription.last_reminder_day = None
    subscription.plan_id = plan.id

    delta_days = (subscription.expires_at - base).days
    _record(
        subscription,
        SubscriptionEventType.RENEWED,
        old_expires_at=old_expires_at,
        days_delta=delta_days,
        payment_id=payment_id,
        admin_id=admin_id,
        comment=f"Продление: {plan.title}",
    )
    log.info(
        "subscription.extended",
        subscription_id=subscription.id,
        days=delta_days,
        expires_at=subscription.expires_at.isoformat(),
    )
    return subscription


def add_days(
    subscription: Subscription,
    days: int,
    *,
    event: SubscriptionEventType = SubscriptionEventType.BONUS,
    admin_id: int | None = None,
    comment: str | None = None,
    now: dt.datetime | None = None,
) -> Subscription:
    """Бонусные дни: реферальные, компенсация за аварию, ручная правка админа."""
    moment = now or utcnow()
    old_expires_at = subscription.expires_at

    if subscription.expires_at is None:
        # Подписка ещё не активирована — дни лягут при активации через бонус пользователя.
        _record(subscription, event, old_expires_at=None, days_delta=days, admin_id=admin_id, comment=comment)
        return subscription

    base = ensure_utc(subscription.expires_at)
    subscription.expires_at = max(base, moment) + dt.timedelta(days=days)
    subscription.grace_until = subscription.expires_at + dt.timedelta(days=settings.subscription.grace_days)
    if days > 0 and subscription.status in (SubscriptionStatus.EXPIRED, SubscriptionStatus.GRACE):
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.last_reminder_day = None
    _record(
        subscription,
        event,
        old_expires_at=old_expires_at,
        days_delta=days,
        admin_id=admin_id,
        comment=comment,
    )
    return subscription


def refresh_status(subscription: Subscription, *, now: dt.datetime | None = None) -> SubscriptionStatus:
    """Пересчитывает статус по датам: active → grace → expired."""
    moment = now or utcnow()
    if subscription.status in (SubscriptionStatus.PENDING, SubscriptionStatus.CANCELLED):
        return subscription.status
    if subscription.expires_at is None:
        return subscription.status

    expires_at = ensure_utc(subscription.expires_at)
    grace_until = ensure_utc(subscription.grace_until) if subscription.grace_until else expires_at

    previous = subscription.status
    if moment <= expires_at:
        subscription.status = SubscriptionStatus.ACTIVE
    elif moment <= grace_until:
        subscription.status = SubscriptionStatus.GRACE
    else:
        subscription.status = SubscriptionStatus.EXPIRED

    if subscription.status is not previous:
        event = (
            SubscriptionEventType.GRACE_STARTED
            if subscription.status is SubscriptionStatus.GRACE
            else SubscriptionEventType.EXPIRED
        )
        if subscription.status is not SubscriptionStatus.ACTIVE:
            _record(subscription, event, old_expires_at=subscription.expires_at)
        log.info(
            "subscription.status_refreshed",
            subscription_id=subscription.id,
            old=str(previous),
            new=str(subscription.status),
        )
    return subscription.status


def period_end_for(plan: Plan, *, start: dt.datetime | None = None) -> dt.datetime:
    """Когда закончится подписка, если купить этот тариф сейчас.

    `or 0` — та же страховка, что в `Plan.apply_to`: тариф приезжает
    зеркалом из чужой админки, и пустое поле не должно ронять активацию.
    """
    return add_period(start or utcnow(), months=plan.months or 0, days=plan.extra_days or 0)
