"""Каталог роутеров наружу — для бота и раздела «Каталог» в его админке.

Товары живут в одной таблице `products` у нас. Второй каталог в SQLite бота
завести было бы проще, но тогда цена оказалась бы в двух местах и разошлась
бы в первый же день распродажи. Поэтому схема та же, что у парка роутеров:
данные отдаём по HTTP, их бот показывает, их админка правит.

Здесь же оформление заказа: расчёт сумм, промокоды и снимок цен уже написаны
в `core/services/orders.py`, и дублировать их в чужом коде незачем. Бот
собирает ответы клиента и присылает их одним запросом.

Клиент опознаётся по `tg_id`: у бота свои пользователи в своей базе, у нас
свои в `users`, общего между ними только номер в Telegram.
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.deps import get_session, get_transaction
from api.service_auth import require_token
from core import texts, validators
from core.config import settings
from core.dates import days_left, to_display, utcnow
from core.enums import (
    OFFERED_DELIVERY_METHODS,
    DeliveryMethod,
    DeliverySpeed,
    DeviceStatus,
    OrderItemType,
    OrderStatus,
    PaymentProviderName,
    PaymentPurpose,
    PaymentStatus,
    PromoDiscountType,
    SubscriptionStatus,
    VatCode,
)
from core.errors import describe
from core.models import (
    Delivery,
    Device,
    Notification,
    Order,
    PartnerCallback,
    Payment,
    Plan,
    Product,
    PromoCode,
    Subscription,
    User,
)
from core.notifications import OUTBOX_MAX_ATTEMPTS, PARTNER_MAX_ATTEMPTS
from core.redis_client import RateLimiter
from core.security import normalize_mac
from core.services import (
    activation,
    media,
    order_topics,
    remnawave,
    router_nodes,
    router_shell,
    router_topics,
    settings_service,
)
from core.services import delivery as delivery_service
from core.services import orders as order_service
from core.services import payments as payment_service
from core.services import promo as promo_service
from core.services import routers as routers_service
from core.services import subscriptions as subscription_service

log = structlog.get_logger("api.catalog")

router = APIRouter(
    prefix="/api/v1/catalog",
    tags=["catalog"],
    include_in_schema=False,
    dependencies=[Depends(require_token)],
)


# --- Товары ------------------------------------------------------------------


def _photo_url(product: Product) -> str:
    """Абсолютная ссылка на картинку: её тянет Telegram, а он ходит снаружи."""
    raw = product.photo_url or ""
    if not raw or raw.startswith("http"):
        return raw
    return f"{settings.api.public_base_url.rstrip('/')}{raw}"


def _product_payload(product: Product, *, left: int | None = None) -> dict[str, Any]:
    """Деньги строкой, а не числом: float по дороге теряет копейки.

    `left` — сколько ещё можно продать по нынешнему пределу; считает
    вызывающий, потому что счёт идёт по заказам, а сборка синхронная.
    """
    return {
        "id": product.id,
        "slug": product.slug,
        "title": product.title,
        "subtitle": product.subtitle or "",
        "description": product.description or "",
        "model_code": product.model_code or "",
        "price": str(product.price),
        "old_price": str(product.old_price) if product.old_price is not None else "",
        "vat_code": str(product.vat_code),
        "stock": product.stock,
        # Сколько осталось продать. `None` — вызывающий предел не считал.
        "stock_left": left,
        "allow_preorder": product.allow_preorder,
        "in_stock": order_service.sellable(product, left),
        "is_active": product.is_active,
        "sort_order": product.sort_order,
        "specs": product.specs or {},
        "photo_url": _photo_url(product),
        "photo_path": product.photo_url or "",
    }


@router.get("/products")
async def list_products(
    session: AsyncSession = Depends(get_session),
    include_hidden: bool = Query(default=False, alias="all"),
) -> dict:
    """Список моделей. Боту — только то, что продаётся, админке — всё."""
    query = select(Product).order_by(Product.sort_order, Product.id)
    if not include_hidden:
        query = query.where(Product.is_active.is_(True))
    products = list(await session.scalars(query))
    left = await order_service.units_left_map(session, products)
    return {
        "total": len(products),
        "currency": settings.app.currency,
        "products": [
            _product_payload(product, left=left[product.id]) for product in products
        ],
    }


async def _product_or_404(session: AsyncSession, product_id: int) -> Product:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return product


@router.get("/products/{product_id}")
async def product_card(product_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Карточка одного товара — с тем же пределом, что и список.

    Без предела карточка считала наличие по числу на складе и звала
    покупать роутер, разобранный заказами: в списке он был «нет в наличии»,
    а внутри — с кнопкой «Купить», по которой приходил отказ."""
    product = await _product_or_404(session, product_id)
    left = await order_service.units_left(session, product)
    return {
        "product": _product_payload(product, left=left),
        "currency": settings.app.currency,
    }


def _iso_dt(value) -> str | None:
    return value.isoformat() if value else None


def _decimal(raw: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(raw).replace(",", ".").strip() or default)
    except InvalidOperation:
        return Decimal(default)


def _int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip() or default)
    except ValueError:
        return default


def _price(raw: Any, fallback: str) -> Decimal | None:
    """Цена из формы. `None` — отрицательная, то есть опечатка.

    Поле в форме текстовое, и минус в нём никто не ловил. Отрицательная
    цена не отказ оформления: сумма заказа считается и упирается в ноль,
    то есть роутер уезжает даром, а заказ выглядит оплаченным на ноль
    рублей. Заметить это можно только по выручке."""
    value = _decimal(raw, fallback)
    return None if value < 0 else value


def _specs(raw: Any) -> dict[str, str] | None:
    """Характеристики приходят готовым объектом или строкой JSON из формы."""
    if isinstance(raw, dict):
        return {str(key): str(value) for key, value in raw.items()}
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): str(value) for key, value in parsed.items()}


@router.post("/products/{product_id}")
async def save_product(
    product_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Сохранение карточки из админки бота. `product_id = 0` — создание новой."""
    product = await session.get(Product, product_id) if product_id else None
    creating = product is None

    title = str(payload.get("title", "")).strip()
    if creating:
        slug = str(payload.get("slug", "")).strip().lower()
        if not slug:
            return {"ok": False, "error": "Нужен slug — короткое имя латиницей."}
        exists = await session.scalar(select(Product).where(Product.slug == slug))
        if exists is not None:
            return {"ok": False, "error": "Товар с таким slug уже есть."}
        if not title:
            return {"ok": False, "error": "Нужно название."}
        product = Product(slug=slug, title=title, price=Decimal("0"))
        session.add(product)

    # Отсутствующий ключ и пустые характеристики — разные вещи: первое значит
    # «не трогай», и стирать ими заполненную таблицу нельзя. У новой карточки
    # значения по умолчанию ещё не проставлены — там пусто, а не None.
    specs = _specs(payload.get("specs")) if "specs" in payload else (product.specs or {})
    if specs is None:
        return {"ok": False, "error": 'Характеристики: ожидается объект JSON вида {"Порты": "3 LAN"}.'}

    product.title = title or product.title
    product.subtitle = str(payload.get("subtitle", "")).strip()
    product.description = str(payload.get("description", "")).strip()
    product.model_code = str(payload.get("model_code", "")).strip()
    price = _price(payload.get("price"), str(product.price))
    if price is None:
        return {"ok": False, "error": "Цена не может быть отрицательной."}
    product.price = price
    old_price = str(payload.get("old_price", "")).strip()
    if old_price:
        was = _price(old_price, "0")
        if was is None:
            return {"ok": False, "error": "Старая цена не может быть отрицательной."}
        product.old_price = was
    else:
        product.old_price = None
    product.stock = _int(payload.get("stock"), product.stock)
    product.sort_order = _int(payload.get("sort_order"), product.sort_order)
    product.is_active = bool(payload.get("is_active"))
    product.allow_preorder = bool(payload.get("allow_preorder"))
    product.specs = specs

    vat = str(payload.get("vat_code", "")).strip()
    if vat:
        try:
            product.vat_code = VatCode(vat)
        except ValueError:
            return {"ok": False, "error": "Неизвестный код НДС."}

    # Ссылку на картинку разрешаем задать вручную: фото могло лежать на чужом
    # хостинге ещё до того, как появилась загрузка файлом.
    if "photo_path" in payload:
        photo_path = str(payload.get("photo_path", "")).strip()
        if not photo_path and product.photo_url:
            media.delete_image(product.photo_url)
        product.photo_url = photo_path or None

    await session.flush()
    log.info(
        "catalog.product_saved",
        product_id=product.id,
        created=creating,
        price=str(product.price),
        stock=product.stock,
    )
    return {"ok": True, "product": _product_payload(product)}


@router.post("/products/{product_id}/photo")
async def upload_photo(
    product_id: int,
    photo: UploadFile = File(...),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Картинка приходит файлом из формы админки и ложится в наш том `/media`."""
    product = await _product_or_404(session, product_id)
    try:
        saved = media.save_image(
            await photo.read(), photo.content_type or "", prefix=f"product-{product.id}"
        )
    except media.MediaError as exc:
        return {"ok": False, "error": str(exc)}

    media.delete_image(product.photo_url)
    product.photo_url = saved
    await session.flush()
    return {"ok": True, "product": _product_payload(product)}


@router.post("/manage/banner")
async def upload_banner(banner: UploadFile = File(...)) -> dict:
    """Картинка над главным меню бота: файл из админки в наш том `/media`.

    Ссылкой её просить бесполезно: чужие адреса протухают, а класть баннер
    рядом с товарами оператору некуда. Возвращаем готовый абсолютный адрес —
    картинку по нему тянет Telegram, а он ходит снаружи.

    Прежнюю не удаляем: сообщения с ней уже разосланы клиентам, и битая
    картинка в старой переписке хуже одного лишнего файла на диске.
    """
    try:
        saved = media.save_image(
            await banner.read(), banner.content_type or "", prefix="banner"
        )
    except media.MediaError as exc:
        return {"ok": False, "error": str(exc)}

    url = f"{settings.api.public_base_url.rstrip('/')}{saved}"
    log.info("catalog.banner_uploaded", url=url)
    return {"ok": True, "url": url}


LANDING_IMAGE_SETTINGS = {
    "logo": "landing.logo_url",
    "favicon": "landing.favicon_url",
    "hero": "landing.hero_image_url",
}
"""Что можно загрузить для витрины: знак в шапке и значок вкладки.

Две картинки, а не одна: в шапке нужна только буква — рядом с названием,
высотой в строку, мелкие детали слипаются; во вкладке знак целиком, там он
квадратный и узнаётся именно по картинке."""


@router.post("/manage/landing-image/{kind}")
async def upload_landing_image(
    kind: str,
    image: UploadFile = File(...),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Логотип витрины или значок вкладки: файл из админки в наш том `/media`.

    Сразу записываем адрес в настройку — иначе оператору пришлось бы копировать
    ссылку руками во второе поле, а промахнувшись, он получил бы витрину
    без знака и не понял почему.
    """
    key = LANDING_IMAGE_SETTINGS.get(kind)
    if key is None:
        return {"ok": False, "error": "Неизвестная картинка витрины."}

    try:
        saved = media.save_image(await image.read(), image.content_type or "", prefix=f"landing-{kind}")
    except media.MediaError as exc:
        return {"ok": False, "error": str(exc)}

    # Путь, а не абсолютный адрес: витрину открывают и по другому домену,
    # и ссылка с прежним именем хоста после переезда вела бы в никуда.
    await settings_service.set_setting(session, key, saved)
    log.info("catalog.landing_image_uploaded", kind=kind, path=saved)
    return {"ok": True, "url": saved}


@router.get("/manage/landing")
async def landing_settings(session: AsyncSession = Depends(get_session)) -> dict:
    """Что сейчас стоит у витрины — для формы в админке."""
    return {
        "ok": True,
        "logo_url": await settings_service.get_str(session, "landing.logo_url"),
        "favicon_url": await settings_service.get_str(session, "landing.favicon_url"),
        "hero_image_url": await settings_service.get_str(session, "landing.hero_image_url"),
    }


@router.post("/products/{product_id}/delete")
async def delete_product(product_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Удаление карточки. Прошлые заказы не страдают: в них лежит снимок
    названия и цены, а ссылка на товар обнуляется самой базой."""
    product = await _product_or_404(session, product_id)
    title = product.title
    media.delete_image(product.photo_url)
    await session.delete(product)
    log.info("catalog.product_deleted", product_id=product_id, title=title)
    return {"ok": True}


# --- Сроки подписки ----------------------------------------------------------
#
# Срок выбирается вместе с роутером: без него оплата не из чего создаёт подписку,
# и приехавший роутер нечем активировать. Это те же тарифы, по которым считается
# цена и продление, — второго списка сроков заводить нельзя.


def _plan_payload(plan: Plan) -> dict[str, Any]:
    return {
        "id": plan.id,
        "slug": plan.slug,
        "title": plan.title,
        "description": plan.description or "",
        "months": plan.months,
        "extra_days": plan.extra_days,
        "price": str(plan.price),
        "old_price": str(plan.old_price) if plan.old_price is not None else "",
        "price_per_month": str(plan.price_per_month),
        "is_active": plan.is_active,
        "is_default": plan.is_default,
        "sort_order": plan.sort_order,
    }


@router.get("/plans")
async def list_plans(
    session: AsyncSession = Depends(get_session),
    include_hidden: bool = Query(default=False, alias="all"),
) -> dict:
    query = select(Plan).order_by(Plan.sort_order, Plan.months)
    if not include_hidden:
        query = query.where(Plan.is_active.is_(True))
    plans = list(await session.scalars(query))
    return {"total": len(plans), "plans": [_plan_payload(plan) for plan in plans]}


TARIFF_SLUG_PREFIX = "tariff-"
"""Признак срока, приехавшего из тарифов бота. Свои когда-то заводились руками
и различались бы только на глаз — префикс делает происхождение явным."""


@router.post("/plans/sync")
async def sync_plans(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Зеркалит тарифы бота в наши сроки подписки.

    Единственное место правки — раздел «Тарифы» в админке бота. Наша цепочка
    считает по `plans` (цена заказа, срок активации, продление), поэтому тарифы
    приезжают сюда как есть и обновляются целиком.

    Всё, чего в присланном списке нет, выключается — включая сроки, заведённые
    здесь раньше руками: два источника цен на одно и то же расходятся в первый
    же день. Не удаляем: на них ссылаются оплаченные заказы и подписки.
    """
    incoming = payload.get("tariffs")
    if not isinstance(incoming, list):
        return {"ok": False, "error": "Ожидается список тарифов."}

    seen: set[str] = set()
    created = updated = 0
    for raw in incoming:
        if not isinstance(raw, dict):
            continue
        tariff_id = _int(raw.get("id"))
        days = _int(raw.get("days"))
        if not tariff_id or days <= 0:
            continue

        price = _price(raw.get("price"), "0")
        if price is None:
            # Отрицательная цена тарифа не отказ оформления: она вычтется из
            # суммы заказа и уйдёт клиенту скидкой. Такой тариф пропускаем —
            # он не попадёт в `seen` и будет выключен ниже вместе с прочими
            # исчезнувшими. Продавать по цене, которой быть не может, хуже,
            # чем не продавать.
            log.warning(
                "catalog.tariff_price_negative",
                tariff_id=tariff_id,
                price=str(raw.get("price")),
            )
            continue

        slug = f"{TARIFF_SLUG_PREFIX}{tariff_id}"
        seen.add(slug)
        plan = await session.scalar(select(Plan).where(Plan.slug == slug))
        if plan is None:
            plan = Plan(slug=slug, title="", months=0, price=Decimal("0"))
            session.add(plan)
            created += 1
        else:
            updated += 1

        plan.title = str(raw.get("name", "")).strip()[:200] or f"{days} дн."
        plan.description = str(raw.get("description") or "").strip()
        # Их тариф меряется днями, и переводить их в месяцы нельзя: «30 дней»
        # и «месяц» — разные сроки в феврале.
        plan.months = 0
        plan.extra_days = days
        plan.price = price
        plan.is_active = bool(raw.get("is_active", True))
        plan.sort_order = _int(raw.get("sort_order"), 100)

    stale = await session.scalars(
        select(Plan).where(Plan.is_active.is_(True), Plan.slug.notin_(seen or {""}))
    )
    hidden = 0
    for plan in stale:
        plan.is_active = False
        hidden += 1

    log.info("catalog.plans_synced", created=created, updated=updated, hidden=hidden)
    return {"ok": True, "created": created, "updated": updated, "hidden": hidden}


@router.post("/plans/{plan_id}")
async def save_plan(
    plan_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Сохранение срока из админки бота. `plan_id = 0` — создание нового."""
    plan = await session.get(Plan, plan_id) if plan_id else None
    creating = plan is None
    title = str(payload.get("title", "")).strip()

    if creating:
        slug = str(payload.get("slug", "")).strip().lower()
        if not slug:
            return {"ok": False, "error": "Нужен slug — короткое имя латиницей."}
        if await session.scalar(select(Plan).where(Plan.slug == slug)) is not None:
            return {"ok": False, "error": "Срок с таким slug уже есть."}
        if not title:
            return {"ok": False, "error": "Нужно название."}
        plan = Plan(slug=slug, title=title, months=1, price=Decimal("0"))
        session.add(plan)

    plan.title = title or plan.title
    plan.description = str(payload.get("description", "")).strip()
    plan.months = max(_int(payload.get("months"), plan.months), 0)
    # `or 0`: у только что заведённого тарифа поле ещё пустое — умолчание
    # колонки проставляется при записи, а `max` считается до неё. Без
    # этого создание тарифа без «дополнительных дней» падало пятисоткой.
    plan.extra_days = max(_int(payload.get("extra_days"), plan.extra_days or 0), 0)
    price = _price(payload.get("price"), str(plan.price))
    if price is None:
        return {"ok": False, "error": "Цена не может быть отрицательной."}
    plan.price = price
    old_price = str(payload.get("old_price", "")).strip()
    if old_price:
        was = _price(old_price, "0")
        if was is None:
            return {"ok": False, "error": "Старая цена не может быть отрицательной."}
        plan.old_price = was
    else:
        plan.old_price = None
    plan.sort_order = _int(payload.get("sort_order"), plan.sort_order)
    plan.is_active = bool(payload.get("is_active"))

    if plan.months <= 0 and plan.extra_days <= 0:
        return {"ok": False, "error": "Срок пустой: укажите месяцы или дни."}

    await session.flush()
    log.info("catalog.plan_saved", plan_id=plan.id, created=creating, months=plan.months)
    return {"ok": True, "plan": _plan_payload(plan)}


@router.post("/plans/{plan_id}/delete")
async def delete_plan(plan_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Удаление срока. Оплаченные подписки не страдают: у них свой снимок
    условий, а ссылка на тариф обнуляется самой базой."""
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    await session.delete(plan)
    log.info("catalog.plan_deleted", plan_id=plan_id, title=plan.title)
    return {"ok": True}


# --- Доставка и проверка полей ----------------------------------------------


@router.get("/delivery")
async def delivery_options(session: AsyncSession = Depends(get_session)) -> dict:
    """Варианты доставки для экрана оформления — скорость, без цен.

    Цену называет оператор после того, как заказ оформлен: она зависит от
    города и габаритов, и обещать её заранее нечестно. До этого была попытка
    считать по тарифным зонам — цену всё равно перебивали руками, а город,
    которого в зонах не оказалось, останавливал оформление у живого клиента.
    """
    return {
        "ok": True,
        "options": [
            {
                "speed": str(option.speed),
                "title": option.title,
                "description": option.description,
            }
            for option in await delivery_service.speed_options(session)
        ],
        # Перевозчика выбирает клиент: пункт выдачи он ищет на карте, а карта
        # у каждого своя. Ссылку отдаём готовой — бот её только показывает.
        "carriers": [
            {
                "method": str(option.method),
                "title": option.title,
                "pickup_url": option.pickup_url,
            }
            for option in await delivery_service.carrier_options(session)
        ],
    }


_CLEANERS = {
    "name": validators.clean_full_name,
    "phone": validators.clean_phone,
    "city": validators.clean_city,
    "address": validators.clean_address,
    "pvz": validators.clean_pvz,
}

_COMPLAINTS = {
    "name": "Нужны фамилия и имя целиком, буквами. Например: Иванов Иван",
    "phone": "Не похоже на российский номер. Например: +7 900 123-45-67",
    "city": "Название города буквами, без цифр",
    "address": "Адрес слишком короткий — улица, дом, квартира",
    "pvz": "Пункт выдачи слишком короткий",
}


@router.post("/validate")
async def validate_field(payload: dict) -> dict:
    """Проверка одного поля заказа.

    Правила живут в `core/validators.py` и повторять их в чужом боте нельзя:
    разъехавшись, они пропустят телефон, на который потом не дозвонится
    перевозчик. Бот спрашивает по полю за шаг и получает уже причёсанное
    значение — телефон в едином формате, лишние пробелы убраны.
    """
    field = str(payload.get("field", "")).strip()
    cleaner = _CLEANERS.get(field)
    if cleaner is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="unknown_field")

    value = cleaner(str(payload.get("value", "")))
    if not value:
        return {"ok": False, "error": _COMPLAINTS[field]}
    return {"ok": True, "value": value}


# --- Клиент и его роутер -----------------------------------------------------


@router.post("/clients")
async def register_client(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Заводит клиента при первом обращении в бот.

    До каталога клиент появлялся у нас только вместе с заказом, и до тех пор
    роутер не к кому было привязать: оператор вводит MAC при отгрузке, а строки
    в `users` ещё нет. Поэтому бот отмечается здесь при входе.
    """
    user = await _user_by_tg(session, payload, create=True)
    username = str(payload.get("username", "")).strip()[:64]
    first_name = str(payload.get("first_name", "")).strip()[:128]
    # Имя в Telegram меняется, и хранить первое навсегда незачем.
    if username and user.username != username:
        user.username = username
    if first_name and user.first_name != first_name:
        user.first_name = first_name
    return {"ok": True, "id": user.id}


@router.get("/my-router/available")
async def my_router_available(tg_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Есть ли клиенту что показывать на экране «Мой роутер».

    Спрашивается при отрисовке главного меню, поэтому здесь только два
    индексных запроса и ни одного обращения к панели: полный `/my-router`
    ждёт от неё срок подписки до трёх секунд, и в меню это недопустимо.

    Правило то же, что на самом экране: показывать, когда есть роутер или
    заказ. Без того и другого кнопка вела к «роутера у вас нет» — клиент,
    зашедший в бота впервые, получал экран про покупку, которой не было.
    """
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        return {"show": False}
    has_device = await session.scalar(
        select(Device.id).where(Device.user_id == user.id).limit(1)
    )
    if has_device is not None:
        return {"show": True}
    has_order = await session.scalar(
        select(Order.id).where(Order.user_id == user.id).limit(1)
    )
    return {"show": has_order is not None}


@router.get("/my-router")
async def my_router(
    tg_id: int, device_id: int = 0, session: AsyncSession = Depends(get_session)
) -> dict:
    """Экран «Мой роутер»: что с устройством и подпиской.

    Роутер привязывается к клиенту оператором при отгрузке — по MAC, который
    уходит в посылке. Поэтому здесь же показывается и состояние заказа: пока
    роутер в пути, это единственное, что клиенту интересно.

    Роутеров у клиента может быть несколько: купил второй на дачу, поменял
    по гарантии. Раньше отдавался только последний по номеру, и первый просто
    исчезал с экрана вместе со своей подпиской. Теперь отдаётся список, а
    `device_id` выбирает, чьи показания разворачивать.

    Показания разворачиваются для одного: срок подписки знает панель, и спросить
    её по каждому роутеру значит сложить их ожидания в одном экране.
    """
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        return {"has_client": False, "routers": [], "router": None, "order": None}

    # Роутер клиента — привязанный к нему либо к его заказу, но ещё ни к кому:
    # привязка «к заказу» не всегда проставляет клиента, и экран «Мой роутер»
    # отвечал «не числится» рядом с заказом «✓ Роутер работает». Чужой
    # роутер по своему заказу не показываем: его могли передать другому
    # клиенту по гарантии, и тогда он уже не этого клиента.
    own_orders = select(Order.id).where(Order.user_id == user.id)
    devices = list(
        await session.scalars(
            select(Device)
            .where(
                or_(
                    Device.user_id == user.id,
                    and_(Device.user_id.is_(None), Device.order_id.in_(own_orders)),
                )
            )
            .order_by(Device.id.desc())
        )
    )
    order = await session.scalar(
        select(Order)
        .where(Order.user_id == user.id)
        .order_by(Order.id.desc())
        .options(selectinload(Order.delivery), selectinload(Order.items))
    )

    now = utcnow()
    current = None
    if devices:
        current = next((d for d in devices if d.id == device_id), devices[0])

    router_payload = None
    if current is not None:
        # Срок знает панель: подписку роутеру выдаёт она, а не мы.
        panel_until = None
        if settings.remnawave.is_configured:
            try:
                account = await asyncio.wait_for(activation.panel_account_of(current), timeout=3)
                panel_until = activation.panel_expiry_of(account)
            except TimeoutError:
                log.warning("catalog.panel_timeout", device_id=current.id)

        router_payload = {
            "id": current.id,
            "mac": current.mac,
            # Ручка клиентская, поэтому и модель тут клиентская: «Роутер Basic»,
            # а не `cudy,wr3000s-v1`. Имя платы клиенту ничего не говорит и
            # рекламирует чужого производителя — решение заказчика от 24 августа
            # 2026. Оператору настоящая модель видна в парке и в карточке
            # устройства, куда она и приезжает из телеметрии.
            "model": texts.router_model_title(current.board or current.model),
            "status": str(current.status),
            "online": current.frp_online
            or current.is_online(threshold_min=settings.subscription.heartbeat_offline_min, now=now),
            "activated": current.activated_at is not None,
            "clients": (current.clients_wifi or 0) + (current.clients_dhcp or 0),
            "uptime_sec": current.uptime_sec or 0,
            "rx_bytes": current.rx_bytes or 0,
            "tx_bytes": current.tx_bytes or 0,
            # `None`, а не ноль, когда роутер ещё не отвечал: ноль процентов
            # загрузки — это показание, а «не сообщал» — его отсутствие.
            "cpu_pct": current.cpu_pct,
            "ram_pct": current.ram_pct,
            # Когда показания сняты. Без этого клиент читает их как «сейчас»,
            # а снимаются они раз в полчаса: увидев «на связи» у роутера,
            # который выключили десять минут назад, он решит, что мы врём.
            "polled_at": _iso_dt(current.last_poll_at),
            "until": panel_until.isoformat() if panel_until else None,
            "active": bool(panel_until and panel_until > now),
        }

    return {
        "has_client": True,
        # Тот же адрес, что и в карточке заказа: инструкция одна, и клиент
        # не должен получать в сообщении одну ссылку, а на экране другую.
        "instruction_url": await _instruction_url(session),
        # Список — без обращения к панели: он нужен, чтобы нарисовать кнопки
        # выбора, а срок разворачивается только у выбранного.
        "routers": [
            {
                "id": device.id,
                "mac": device.mac,
                "model": texts.router_model_title(device.board or device.model),
                "online": device.frp_online
                or device.is_online(
                    threshold_min=settings.subscription.heartbeat_offline_min, now=now
                ),
                "activated": device.activated_at is not None,
            }
            for device in devices
        ],
        "router": router_payload,
        "order": _order_payload(order) if order is not None else None,
    }


UPDATE_ATTEMPTS_PER_HOUR = 3
"""Сколько раз в час клиент может попросить роутер обновиться.

Не защита от нагрузки, а защита от круга перепрошивок: кнопка запускает
установку образа, после которой роутер перезагружается и минуты три молчит.
Клиент в это время видит «не отвечает» и жмёт ещё раз."""


@router.post("/my-router/update")
async def my_router_update(
    payload: dict, session: AsyncSession = Depends(get_session)
) -> dict:
    """Клиент просит роутер обновиться, не дожидаясь суточного круга.

    Роутер ходит за манифестом раз в сутки сам; кнопка нужна там, где ждать
    сутки нельзя — поддержка выпустила исправление и просит клиента нажать.

    Команда уходит в фон и сессия закрывается сразу: образ весит десятки
    мегабайт, и ответа «поставилось» в пределах запроса не бывает. Поэтому
    отсюда возвращается «запущено», а не «обновлено».
    """
    tg_id = _int(payload.get("tg_id"))
    device_id = _int(payload.get("device_id"))

    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    # Чужой роутер обновить нельзя: device_id приходит из кнопки, а кнопку
    # можно позвать с любым номером.
    query = select(Device).where(Device.user_id == user.id)
    device = await session.scalar(
        query.where(Device.id == device_id) if device_id else query.order_by(Device.id.desc())
    )
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    allowed, _ = await RateLimiter().hit(
        f"router_update:{device.id}",
        limit=UPDATE_ATTEMPTS_PER_HOUR,
        window_sec=3600,
    )
    if not allowed:
        return {"ok": False, "error": "too_often"}

    online = device.frp_online or device.is_online(
        threshold_min=settings.subscription.heartbeat_offline_min
    )
    if not online:
        return {"ok": False, "error": "offline"}

    try:
        result = await router_shell.run_quick(device, "ota_now")
    except router_shell.ShellError as exc:
        log.warning("catalog.router_update_failed", device_id=device.id, error=describe(exc))
        return {"ok": False, "error": "unreachable"}

    # Событие в журнал устройства: оператор должен видеть, что перепрошивку
    # начал клиент, а не он сам и не суточный круг.
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Обновление прошивки запущено клиентом из бота",
    )
    await session.commit()
    log.info("catalog.router_update_started", device_id=device.id, tg_id=tg_id)
    return {"ok": result.ok, "error": "" if result.ok else "unreachable"}


REBOOT_ATTEMPTS_PER_HOUR = 3
"""Сколько раз в час клиент может перезагрузить роутер.

После команды роутер молчит минуты полторы. Клиент в это время видит
«не отвечает» и жмёт снова — без предела он уводил бы устройство в круг
перезагрузок ровно тогда, когда пытается починить.
"""


@router.post("/my-router/reboot")
async def my_router_reboot(
    payload: dict, session: AsyncSession = Depends(get_session)
) -> dict:
    """Клиент перезагружает свой роутер сам.

    Первое, что советует поддержка, и до сих пор это можно было сделать
    только руками оператора: клиент писал в бот, ждал ответа и всё равно
    выдёргивал питание. Кнопка убирает и ожидание, и обращение.

    Питание при этом остаётся запасным путём: команда идёт по SSH через
    туннель, а к молчащему роутеру туннеля нет — на такой случай отвечаем
    «offline», а не тишиной.
    """
    tg_id = _int(payload.get("tg_id"))
    device_id = _int(payload.get("device_id"))

    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    # Чужой роутер перезагрузить нельзя: device_id приходит из кнопки,
    # а кнопку можно позвать с любым номером.
    query = select(Device).where(Device.user_id == user.id)
    device = await session.scalar(
        query.where(Device.id == device_id) if device_id else query.order_by(Device.id.desc())
    )
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    allowed, _ = await RateLimiter().hit(
        f"router_reboot:{device.id}",
        limit=REBOOT_ATTEMPTS_PER_HOUR,
        window_sec=3600,
    )
    if not allowed:
        return {"ok": False, "error": "too_often"}

    online = device.frp_online or device.is_online(
        threshold_min=settings.subscription.heartbeat_offline_min
    )
    if not online:
        return {"ok": False, "error": "offline"}

    try:
        result = await router_shell.run_quick(device, "reboot")
    except router_shell.ShellError as exc:
        log.warning("catalog.router_reboot_failed", device_id=device.id, error=describe(exc))
        return {"ok": False, "error": "unreachable"}

    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Перезагрузка запущена клиентом",
    )
    await session.commit()
    log.info("catalog.router_reboot_started", device_id=device.id, tg_id=tg_id)
    return {"ok": result.ok, "error": "" if result.ok else "unreachable"}


NODE_SWITCHES_PER_WINDOW = 8
NODE_SWITCH_WINDOW_SEC = 600
"""Сколько раз за десять минут клиент может переключить узел или тронуть
переключатель — вместе, одним счётчиком.

Каждое переключение перезапускает сервис доступа, а перезапуск роняет
установленные соединения: секунда, в которую дома всё встаёт. Предел нужен
против петли «не помогло — ещё раз», а не против выбора: серверов в списке
семь, и «шесть в час» не давало перебрать их даже по разу — клиент упирался
в «слишком часто» на середине списка. Восемь за десять минут — это все
серверы по разу с запасом, а петля упрётся в предел на первой же минуте.
"""


async def _switch_too_often(device: Device) -> int:
    """Ноль — можно; иначе сколько секунд ждать.

    Счётчик общий на переключатель и выбор узла: роутер перезапускает сервис
    в обоих случаях, и считать их порознь значило бы разрешить вдвое больше
    перезапусков, чем задумано.
    """
    limiter = RateLimiter()
    bucket = f"router_node:{device.id}"
    allowed, _ = await limiter.hit(
        bucket, limit=NODE_SWITCHES_PER_WINDOW, window_sec=NODE_SWITCH_WINDOW_SEC
    )
    if allowed:
        return 0
    return max(await limiter.seconds_left(bucket), 1)


async def _own_router(session: AsyncSession, tg_id: int, device_id: int) -> Device:
    """Роутер, принадлежащий этому клиенту.

    `device_id` приходит из кнопки, а кнопку можно позвать с любым номером,
    поэтому владение проверяется в запросе, а не после него. Без номера
    берём последний: у клиента с одним роутером кнопка его не передаёт.
    """
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    query = select(Device).where(Device.user_id == user.id)
    device = await session.scalar(
        query.where(Device.id == device_id) if device_id else query.order_by(Device.id.desc())
    )
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return device


def _reachable(device: Device) -> bool:
    """На связи ли роутер. Команды идут по туннелю, к молчащему его нет."""
    return device.frp_online or device.is_online(
        threshold_min=settings.subscription.heartbeat_offline_min
    )


def _nodes_payload(state: router_nodes.State) -> dict:
    return {
        "ok": True,
        "error": "",
        "enabled": state.enabled,
        "current": state.current,
        "nodes": [
            {"id": node.id, "name": node.name, "flag": node.flag, "auto": node.auto}
            for node in state.nodes
        ],
    }


@router.get("/my-router/nodes")
async def my_router_nodes(
    tg_id: int = Query(0),
    device_id: int = Query(0),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Какие узлы есть у роутера и какой выбран.

    Спрашиваем устройство, а не панель: в панели лежит подписка — набор узлов,
    который клиенту выдан, а на роутере то, что он получил и чем пользуется.
    Подписка успела обновиться, роутер её ещё не перечитал — и выбор
    из панельного списка попал бы в пустоту.

    Отказ здесь не ошибка приложения: на прошивке без скрипта управления
    список просто не читается, и экран показывает роутер без этого блока.
    """
    device = await _own_router(session, tg_id, device_id)
    if not _reachable(device):
        return {"ok": False, "error": "offline", "nodes": [], "current": "", "enabled": True}

    try:
        state = await router_nodes.read(device)
    except (router_nodes.NodeError, router_shell.ShellError) as exc:
        log.info("catalog.router_nodes_unavailable", device_id=device.id, error=describe(exc))
        return {"ok": False, "error": "unsupported", "nodes": [], "current": "", "enabled": True}

    return _nodes_payload(state)


@router.post("/my-router/node")
async def my_router_select_node(
    payload: dict, session: AsyncSession = Depends(get_session)
) -> dict:
    """Клиент выбирает узел сам.

    До сих пор это делал оператор руками через панель роутера, и клиент,
    у которого один узел отвечает хуже другого, ждал ответа поддержки ради
    одной настройки.
    """
    device = await _own_router(
        session, _int(payload.get("tg_id")), _int(payload.get("device_id"))
    )
    node_id = str(payload.get("node_id") or "").strip()

    wait = await _switch_too_often(device)
    if wait:
        return {"ok": False, "error": "too_often", "retry_after": wait}

    if not _reachable(device):
        return {"ok": False, "error": "offline"}

    try:
        state = await router_nodes.select(device, node_id)
    except router_nodes.NodeError as exc:
        return {"ok": False, "error": "refused", "message": str(exc)}
    except router_shell.ShellError as exc:
        log.warning("catalog.router_node_failed", device_id=device.id, error=describe(exc))
        return {"ok": False, "error": "unreachable"}

    # Событие в журнал устройства: оператор, разбирая обращение «стало хуже»,
    # должен видеть, что узел сменил клиент, а не круг обновления.
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message=f"Клиент выбрал узел {node_id}",
    )
    await session.commit()
    return _nodes_payload(state)


@router.post("/my-router/service")
async def my_router_service(payload: dict, session: AsyncSession = Depends(get_session)) -> dict:
    """Переключатель сервиса доступа.

    Российские сайты идут напрямую и без него, поэтому выключают редко — но
    бывает сервис, который спотыкается именно о зарубежный маршрут, и клиент
    без этой кнопки идёт в поддержку с «не работает приложение банка».
    """
    device = await _own_router(
        session, _int(payload.get("tg_id")), _int(payload.get("device_id"))
    )
    enabled = bool(payload.get("enabled"))

    wait = await _switch_too_often(device)
    if wait:
        return {"ok": False, "error": "too_often", "retry_after": wait}

    if not _reachable(device):
        return {"ok": False, "error": "offline"}

    try:
        state = await router_nodes.set_enabled(device, enabled)
    except router_nodes.NodeError as exc:
        return {"ok": False, "error": "refused", "message": str(exc)}
    except router_shell.ShellError as exc:
        log.warning("catalog.router_service_failed", device_id=device.id, error=describe(exc))
        return {"ok": False, "error": "unreachable"}

    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Клиент включил сервис доступа" if enabled else "Клиент выключил сервис доступа",
    )
    await session.commit()
    return _nodes_payload(state)


@router.get("/subscriptions")
async def subscriptions_snapshot(session: AsyncSession = Depends(get_session)) -> dict:
    """Все подписки клиентов с Telegram — для зеркала в базе бота.

    Его дашборд, фильтры, рассылки и шапка карточки клиента читают одно поле
    `users.subscription_end_date` в его собственной базе. Подписка роутера живёт
    у нас, и без зеркала там честное «Без подписки» — сколько экранов ни правь.
    Поэтому отдаём снимок целиком, а бот раскладывает его по своим строкам.
    """
    rows = await session.execute(
        select(User.tg_id, Subscription.status, Subscription.expires_at)
        .join(Subscription, Subscription.user_id == User.id)
        .where(User.tg_id.is_not(None))
        .order_by(Subscription.id)
    )
    latest: dict[int, dict] = {}
    for tg_id, state, expires_at in rows:
        # Подписок у человека может быть несколько за историю; в базе бота
        # поле одно, и туда должна попасть самая дальняя по сроку.
        candidate = _iso_dt(expires_at)
        current = latest.get(tg_id)
        if current is not None:
            if candidate is None:
                # Ожидающая активации срока не имеет вовсе. Затирать ею
                # действующую нельзя: бот такие строки пропускает, и дата
                # у клиента застывает на прежней навсегда.
                continue
            if current["until"] is not None and current["until"] >= candidate:
                continue
        latest[tg_id] = {
            "tg_id": tg_id,
            "status": str(state),
            "until": candidate,
            "panel_username": "",
            "panel_short_uuid": "",
        }

    # Учётка панели — вторая половина зеркала. Шапка их карточки и вкладка
    # «Ключи» смотрят не на срок, а на ключ учётки в их строке клиента;
    # заводим учётку мы, и без этого поля у клиента с работающим роутером
    # стояло «Без ключа». Учётки берём по telegramId, который сами же
    # проставляем при активации.
    for tg_id, account in (await _router_accounts_by_client()).items():
        row = latest.get(tg_id)
        if row is not None:
            row["panel_username"] = account.username
            row["panel_short_uuid"] = account.short_uuid

    return {"total": len(latest), "subscriptions": list(latest.values())}


async def _router_accounts_by_client() -> dict[int, remnawave.RemnaUser]:
    """Роутерные учётки панели по клиенту — одна на каждого, самая дальняя по сроку.

    Один запрос списком на весь круг, а не по учётке на клиента: панель
    отвечает списком за то же время, что и одной строкой, а клиентов сотни.

    Учётки подписки для телефона (`tg{id}` без MAC) пропускаем: они боту
    и так свои, он их завёл сам и держит в собственных полях. Без панели
    или при её молчании зеркало срока обязано работать как прежде — ключ
    тогда просто не доезжает до следующего круга.
    """
    panel = remnawave.client()
    if not panel.is_configured:
        return {}
    try:
        accounts = await panel.users()
    except Exception as exc:  # noqa: BLE001 — панель чужая, причина в лог, срок важнее
        log.warning("catalog.panel_accounts_unavailable", error=describe(exc))
        return {}

    best: dict[int, remnawave.RemnaUser] = {}
    for account in accounts:
        if not account.telegram_id or not account.short_uuid:
            continue
        if account.username.strip().lower() == f"tg{account.telegram_id}":
            continue
        current = best.get(account.telegram_id)
        if current is None or account.expire_at > current.expire_at:
            best[account.telegram_id] = account
    return best


BOT_PAYMENT_STATUSES = {
    PaymentStatus.SUCCEEDED: "succeeded",
    PaymentStatus.PENDING: "pending",
    PaymentStatus.WAITING_FOR_CAPTURE: "processing",
    PaymentStatus.CANCELED: "canceled",
    PaymentStatus.FAILED: "failed",
    PaymentStatus.REFUNDED: "refunded",
}
"""Наши статусы словами их таблицы: карточка клиента красит их по своему
словарю, и незнакомое слово там висит серым без перевода."""

BOT_PROVIDER_TITLES = {
    PaymentProviderName.PLATEGA: "Platega",
    PaymentProviderName.YOOKASSA: "YooKassa",
    PaymentProviderName.CRYPTOBOT: "CryptoBot",
    PaymentProviderName.COD: "При получении",
    PaymentProviderName.MANUAL: "Вручную",
}

BOT_PAYMENT_TYPES = {
    PaymentPurpose.ORDER: "router_order",
    PaymentPurpose.DELIVERY: "delivery",
}
"""Тип платежа в их разметке. Подписка типа не получает: это их родной
случай, и они показывают его по числу дней, которое мы кладём рядом."""

PAYMENTS_SNAPSHOT_LIMIT = 500


def _since(raw: str) -> dt.datetime | None:
    """Курсор снимка. Кривой — читаем как «с начала», а не падаем: снимок
    зовёт фоновый круг, и ошибка там означала бы, что зеркало встало."""
    if not raw:
        return None
    try:
        value = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


@router.get("/payments/snapshot")
async def payments_snapshot(
    since: str = "",
    limit: int = Query(default=PAYMENTS_SNAPSHOT_LIMIT, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Наши платежи — для зеркала в таблице платежей бота.

    Карточка клиента, страница платежей, аналитика, выручка на главной
    и «оплатил ли приглашённый» у бота читают одну его таблицу. Оплата
    роутера, доставки и продления проходит через нас и туда не попадает —
    и у клиента с оплаченным заказом в карточке стояло «Платежей 0».
    Чинить это по экрану значит чинить вечно: экранов у бота десятки,
    и каждый новый снова не видел бы наших денег. Поэтому отдаём снимок
    в их разметке, а бот раскладывает его по своей таблице.

    Снимок по курсору `updated_at`: бот забирает только то, что менялось
    с прошлого круга, и смена статуса «ожидает → оплачен» доезжает так же,
    как новый платёж.
    """
    query = (
        select(Payment)
        .options(selectinload(Payment.user), selectinload(Payment.order))
        .where(Payment.user.has(User.tg_id.is_not(None)))
    )
    cursor = _since(since)
    if cursor is not None:
        query = query.where(Payment.updated_at > cursor)

    payments = list(
        await session.scalars(query.order_by(Payment.updated_at, Payment.id).limit(limit))
    )

    plan_ids = {payment.plan_id for payment in payments if payment.plan_id}
    plans = {
        plan.id: plan
        for plan in await session.scalars(select(Plan).where(Plan.id.in_(plan_ids or {0})))
    }

    rows = []
    for payment in payments:
        plan = plans.get(payment.plan_id or 0)
        metadata: dict[str, Any] = {
            "source": "shop",
            "purpose": str(payment.purpose),
            "payment_method": BOT_PROVIDER_TITLES.get(payment.provider, str(payment.provider)),
            "description": payment.description or "",
            "order_number": payment.order.public_number if payment.order else "",
        }
        payment_type = BOT_PAYMENT_TYPES.get(payment.purpose, "")
        if payment_type:
            metadata["payment_type"] = payment_type
        if plan is not None:
            # Их разметка подписки: число дней и номер их же тарифа, чтобы
            # карточка показала название. Наш срок помнит его в slug.
            metadata["subscription_days"] = plan.months * 30 + plan.extra_days
            tariff_id = plan.slug.removeprefix(TARIFF_SLUG_PREFIX)
            if plan.slug != tariff_id and tariff_id.isdigit():
                metadata["tariff_id"] = int(tariff_id)

        rows.append(
            {
                "payment_id": f"SHOP_{payment.id}",
                "tg_id": payment.user.tg_id,
                "amount": str(payment.amount),
                "currency": payment.currency,
                "status": BOT_PAYMENT_STATUSES.get(payment.status, str(payment.status)),
                "created_at": _iso_dt(payment.created_at),
                "paid_at": _iso_dt(payment.paid_at),
                "metadata": metadata,
            }
        )

    return {
        "payments": rows,
        "limit": limit,
        "next_since": _iso_dt(payments[-1].updated_at) if payments else since,
    }


# --- Очередь сообщений -------------------------------------------------------
#
# Отправляет их бот: клиент разговаривает с ним, и токен есть только у него.
# Мы кладём готовый текст, бот забирает пачку, отправляет и отчитывается.

# Предел попыток общий со сторожем очереди — см. `core.notifications`.


@router.get("/outbox")
async def outbox(limit: int = 20, session: AsyncSession = Depends(get_session)) -> dict:
    """Что отправить клиентам прямо сейчас."""
    pending = list(
        await session.scalars(
            select(Notification)
            .where(
                Notification.sent_at.is_(None),
                Notification.attempts < OUTBOX_MAX_ATTEMPTS,
            )
            .order_by(Notification.id)
            .limit(max(min(limit, 100), 1))
        )
    )
    return {
        "messages": [
            {
                "id": item.id,
                "tg_id": item.tg_id,
                "text": item.text,
                "buttons": item.buttons or [],
                "kind": item.kind,
                # Пусто — обычное сообщение клиенту, как было. Заполнено —
                # рабочий чат оператора: топик заказа с кнопками.
                "chat_id": item.chat_id,
                "thread_id": item.thread_id,
                "topic_title": item.topic_title or "",
                "order_id": item.order_id,
            }
            for item in pending
        ]
    }


@router.post("/outbox/{message_id}/ack")
async def outbox_ack(
    message_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Отчёт бота о судьбе сообщения.

    `blocked` — клиент закрылся от бота: помечаем его у себя, чтобы не копить
    ему очередь, и сообщение больше не предлагаем. Прочие ошибки просто
    считаем попытками — связь и Telegram отказывают временно.
    """
    message = await session.get(Notification, message_id)
    if message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    if payload.get("ok"):
        message.sent_at = utcnow()
        message.last_error = None
        # Топик заводит бот — право на это есть только у него, — и номер
        # возвращает сюда. Без этого следующее сообщение завело бы заказу
        # второй топик, и переписка разъехалась бы на две ветки.
        thread_id = payload.get("thread_id")
        if thread_id and message.order_id:
            await session.execute(
                update(Order)
                .where(Order.id == message.order_id, Order.tg_topic_id.is_(None))
                .values(tg_topic_id=int(thread_id))
            )
        # Топик «Роутеры» один на всех — его номер живёт в настройке.
        if thread_id and message.kind == router_topics.KIND:
            await router_topics.remember_topic(session, int(thread_id))
        return {"ok": True}

    message.attempts += 1
    message.last_error = str(payload.get("error", ""))[:500]
    # Отказ из рабочего чата (бота выгнали из группы) — не «клиент закрылся
    # от бота»: в карточке роутера `tg_id` — клиент, о котором она, и пометить
    # его заблокировавшим значило бы перестать писать ему напоминания.
    if payload.get("blocked") and message.chat_id:
        message.attempts = OUTBOX_MAX_ATTEMPTS
    elif payload.get("blocked"):
        message.attempts = OUTBOX_MAX_ATTEMPTS
        await session.execute(
            update(User)
            .where(User.tg_id == message.tg_id, User.bot_blocked.is_(False))
            .values(bot_blocked=True, bot_blocked_at=utcnow())
        )
        log.info("catalog.outbox_blocked", tg_id=message.tg_id)
    return {"ok": True}


# --- Чужие колбэки -----------------------------------------------------------
#
# Провайдер шлёт уведомления об оплате по одному адресу на мерчанта — нашему.
# Железо продаём мы, подписку продаёт бот, и его платежи надо передавать ему.
#
# Передавали HTTP-запросом на его адрес, и из контейнера это не работает:
# бот живёт службой на хосте и слушает `127.0.0.1:8081`, а для процесса внутри
# контейнера `127.0.0.1` — это он сам. Здесь направление развёрнуто: бот
# приходит за очередью сам, как приходит за очередью сообщений.

@router.get("/partner-callbacks")
async def partner_callbacks(limit: int = 20, session: AsyncSession = Depends(get_session)) -> dict:
    """Чужие уведомления об оплате, ожидающие бота."""
    pending = list(
        await session.scalars(
            select(PartnerCallback)
            .where(
                PartnerCallback.delivered_at.is_(None),
                PartnerCallback.attempts < PARTNER_MAX_ATTEMPTS,
            )
            .order_by(PartnerCallback.id)
            .limit(max(min(limit, 100), 1))
        )
    )
    return {
        "callbacks": [
            {
                "id": item.id,
                "provider": item.provider,
                "transaction_id": item.transaction_id,
                # Тело — строкой и дословно. Разбирать его здесь незачем:
                # разбирает бот, и всякое наше приведение по дороге стало бы
                # расхождением, заметным на одном платеже из ста.
                "body": item.body,
                "headers": item.headers or {},
            }
            for item in pending
        ]
    }


@router.post("/partner-callbacks/{callback_id}/ack")
async def partner_callback_ack(
    callback_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Отчёт бота: принял он колбэк или нет.

    Без отчёта колбэк предлагается снова — и это правильно: повторная
    обработка того же платежа у бота безопасна (он сверяет статус и метит
    платёж обрабатываемым), а потерянная оплата — нет.
    """
    item = await session.get(PartnerCallback, callback_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    if payload.get("ok"):
        item.delivered_at = utcnow()
        item.last_error = None
        return {"ok": True}

    item.attempts += 1
    item.last_error = str(payload.get("error", ""))[:500]
    return {"ok": True}


# --- Продление ---------------------------------------------------------------
#
# Продлевать подписку роутера умеет только наша цепочка: учётка в панели заведена
# на MAC устройства (`tg{id}_{mac}`), и продление двигает срок именно ей. Их
# собственное продление работает с учёткой `tg{id}` — это подписка для приложения
# на телефоне, к роутеру отношения не имеющая: клиент заплатил бы, а доступ
# на роутере не продлился.


@router.get("/renew")
async def renew_state(tg_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Что показать на экране продления: текущий срок и доступные периоды."""
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    subscription = (
        await subscription_service.get_current(session, user.id) if user is not None else None
    )
    return {
        "has_client": user is not None,
        "subscription": subscription_payload(subscription),
        "plans": await plans_on_sale(session),
    }


def subscription_payload(subscription: Subscription | None) -> dict[str, Any]:
    """The term as the renewal screens show it (the mini app and the router's page)."""
    return {
        "status": str(subscription.status) if subscription else "",
        "until": _iso_dt(subscription.expires_at) if subscription else None,
        # Начало срока — чтобы показать, сколько от него осталось, полосой,
        # а не одной датой. «До 1 октября» человек читает как «ещё долго»
        # хоть первого сентября, хоть тридцатого.
        "since": _iso_dt(subscription.started_at) if subscription else None,
        # Сколько дней осталось, считаем здесь, а не в приложении. По этому
        # же числу уходят напоминания, и второй счёт на экране с ним
        # расходился: приложение округляло вверх и показывало «4 дня»,
        # а сообщение в тот же час говорило «через 3 дня».
        "left": (
            days_left(subscription.expires_at)
            if subscription is not None and subscription.expires_at is not None
            else None
        ),
    }


async def plans_on_sale(session: AsyncSession) -> list[dict[str, Any]]:
    plans = await session.scalars(
        select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.sort_order, Plan.months)
    )
    return [_plan_payload(plan) for plan in plans]


async def _alive_payment(
    session: AsyncSession,
    *,
    purpose: PaymentPurpose,
    amount,
    order_id: int | None = None,
    user_id: int | None = None,
    plan_id: int | None = None,
) -> Payment | None:
    """Живой неоплаченный счёт на ту же сумму, если он ещё есть.

    Кнопку оплаты жмут по нескольку раз: пока идёт ответ, пока грузится
    страница банка, пока клиент думает. Каждое нажатие заводило свой счёт —
    и мусор в платежах, и настоящая возможность заплатить дважды, открыв
    две ссылки подряд.

    Просроченный не переиспользуем: мёртвая ссылка хуже отсутствия — клиент
    нажмёт и упрётся в «срок истёк», не поняв, что делать.
    """
    conditions = [
        Payment.purpose == purpose,
        Payment.status == PaymentStatus.PENDING,
        Payment.amount == amount,
        Payment.confirmation_url.is_not(None),
        or_(Payment.expires_at.is_(None), Payment.expires_at > utcnow()),
    ]
    if order_id is not None:
        conditions.append(Payment.order_id == order_id)
    if user_id is not None:
        conditions.append(Payment.user_id == user_id)
    if plan_id is not None:
        # Сроки приезжают зеркалом из чужой админки, и два разных срока
        # с одной ценой там обычное дело: по сумме счёт совпал бы, а клиент
        # оплатил бы не тот период, который выбрал.
        conditions.append(Payment.plan_id == plan_id)

    return await session.scalar(select(Payment).where(*conditions).order_by(Payment.id.desc()))


@router.post("/renew")
async def renew_start(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Ссылка на оплату продления. Срок двигается уже по факту оплаты."""
    user = await _user_by_tg(session, payload, create=False)
    if user is None:
        return {"ok": False, "error": "Сначала оформите заказ — продлевать пока нечего."}

    plan = await session.get(Plan, _int(payload.get("plan_id")))
    if plan is None or not plan.is_active:
        return {"ok": False, "error": "Этот срок больше не продаётся."}

    # A term that has run out is renewed too: with no grace days the status
    # turns expired the hour it ends, and the reminders sent after that lead
    # here. `get_current` sees only live and pending ones, and an expired
    # client was told his subscription would appear when the router arrives.
    subscription = await subscription_service.get_renewable(session, user.id)
    if subscription is None:
        return {
            "ok": False,
            "error": "Подписки нет. Она появится, когда приедет роутер.",
        }
    return await start_renewal(session, user=user, plan=plan, subscription=subscription)


async def start_renewal(
    session: AsyncSession, *, user: User, plan: Plan, subscription: Subscription
) -> dict:
    """A payment link that extends exactly this subscription (an unpaid one is reused).

    Shared by the mini app and the router's own page: the invoice carries the
    subscription, so the payment extends it and not whichever term is longer.
    """
    if subscription.status is SubscriptionStatus.PENDING:
        # Срок ещё не пошёл: он начнётся, когда роутер первый раз выйдет
        # на связь. Продление к нему прибавить некуда — оплаченные дни
        # такого счёта просто пропадали бы, а деньги мы бы взяли.
        return {
            "ok": False,
            "error": (
                "Срок ещё не идёт — он начнётся, когда роутер выйдет на связь. "
                "Продлить можно будет после этого."
            ),
        }

    alive = await _alive_payment(
        session,
        purpose=PaymentPurpose.SUBSCRIPTION,
        amount=plan.price,
        user_id=user.id,
        plan_id=plan.id,
    )
    # Only an invoice for this very subscription: an owner of two routers
    # renewing both for the same price would otherwise pay one twice.
    if alive is not None and alive.subscription_id == subscription.id:
        log.info("catalog.renew_link_reused", payment_id=alive.id, plan_id=plan.id)
        return {
            "ok": True,
            "pay_url": alive.confirmation_url or "",
            "plan": _plan_payload(plan),
        }

    try:
        payment = await payment_service.start_payment(
            session,
            user=user,
            provider_name=PaymentProviderName.PLATEGA,
            amount=plan.price,
            purpose=PaymentPurpose.SUBSCRIPTION,
            description=f"Продление подписки: {plan.title}",
            plan=plan,
            subscription=subscription,
        )
    except Exception as exc:  # noqa: BLE001 — причина уже описана человеческим языком
        log.warning("catalog.renew_payment_failed", tg_id=user.tg_id, error=describe(exc))
        return {"ok": False, "error": f"Оплата сейчас недоступна: {exc}"}

    return {"ok": True, "pay_url": payment.confirmation_url or "", "plan": _plan_payload(plan)}


def tg_id_of(payload: dict) -> int:
    return _int(payload.get("tg_id"))


# --- Заказ -------------------------------------------------------------------


async def _user_by_tg(session: AsyncSession, payload: dict, *, create: bool) -> User | None:
    """Клиент по номеру в Telegram. У бота своя база пользователей, у нас своя —
    общее между ними только это число."""
    tg_id = _int(payload.get("tg_id"))
    if not tg_id:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="tg_id_required")

    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None and create:
        user = User(
            tg_id=tg_id,
            username=str(payload.get("username", "")).strip()[:64] or None,
            first_name=str(payload.get("first_name", "")).strip()[:128] or None,
        )
        session.add(user)
        await session.flush()
    return user


def _draft(payload: dict) -> order_service.OrderDraft:
    """Черновик из ответов клиента. Значения уже проверены `/validate`,
    но приходят от чужого процесса — приводим повторно."""
    # Скорость выбирает клиент, перевозчика ставит оператор при отгрузке.
    # Незнакомое значение — не отказ: без скорости заказ просто оформится
    # без доставки, а это тише, чем уронить оформление на опечатке.
    speed = delivery_service.parse_speed(str(payload.get("delivery_speed", "")))

    # Перевозчик приходит от клиента: он выбирал пункт выдачи на его карте.
    # Незнакомое или снятое с продажи значение молча заменяем умолчанием —
    # оператор всё равно видит и меняет перевозчика в карточке заказа.
    raw_method = str(payload.get("delivery_method", "")).strip()
    method: DeliveryMethod | None = None
    if raw_method:
        try:
            candidate = DeliveryMethod(raw_method)
        except ValueError:
            candidate = None
        if candidate in OFFERED_DELIVERY_METHODS:
            method = candidate

    to_pvz = bool(payload.get("delivery_to_pvz", True))
    return order_service.OrderDraft(
        product_id=_int(payload.get("product_id")) or None,
        plan_id=_int(payload.get("plan_id")) or None,
        customer_name=validators.clean_full_name(str(payload.get("name", ""))),
        customer_phone=validators.clean_phone(str(payload.get("phone", ""))),
        customer_city=validators.clean_city(str(payload.get("city", ""))),
        delivery_speed=speed,
        delivery_method=method,
        delivery_to_pvz=to_pvz,
        delivery_address="" if to_pvz else validators.clean_address(str(payload.get("address", ""))),
        pvz_address=validators.clean_pvz(str(payload.get("address", ""))) if to_pvz else "",
        promo_code=str(payload.get("promo_code", "")).strip(),
        comment=str(payload.get("comment", "")).strip()[:500],
        utm_source="bot",
    )


def _totals_payload(totals: order_service.OrderTotals) -> dict:
    promo = totals.promo_result
    return {
        "subtotal": str(totals.subtotal),
        "discount": str(totals.discount),
        "delivery": str(totals.delivery),
        "total": str(totals.total),
        "currency": settings.app.currency,
        "product": _product_payload(totals.product) if totals.product else None,
        "plan": _plan_payload(totals.plan) if totals.plan else None,
        "promo": {"code": promo.promo.code, "discount": str(totals.discount)} if promo else None,
    }


@router.post("/orders/quote")
async def quote_order(payload: dict, session: AsyncSession = Depends(get_session)) -> dict:
    """Суммы заказа до его создания — экран подтверждения в боте.

    Клиента здесь не заводим: предпросмотр не повод создавать строку в `users`.
    Пока его нет, промокод «на одного человека» считается неиспользованным —
    при оформлении он будет проверен ещё раз, уже с настоящим id.
    """
    user = await _user_by_tg(session, payload, create=False)
    try:
        totals = await order_service.calculate_totals(
            session, draft=_draft(payload), user_id=user.id if user else 0
        )
    except (order_service.OrderError, promo_service.PromoError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **_totals_payload(totals)}


_CANCELLABLE = (OrderStatus.NEW, OrderStatus.AWAITING_PAYMENT)
"""Пока не оплачен — клиент отменяет сам. Дальше только через поддержку:
деньги уже у нас, и отмена превращается в возврат."""


async def _page_url(session: AsyncSession, key: str, fallback: str) -> str:
    """Адрес страницы для клиента: настройка оператора или наша страница.

    Одно место чтения на весь модуль: адреса нужны в сообщении о доставке,
    на экране «Мой роутер» и в карточке заказа. Разойдись эти чтения
    умолчанием, клиент получил бы в сообщении одну ссылку, а на экране другую.
    """
    configured = str(await settings_service.get_setting(session, key) or "").strip()
    if configured:
        return configured
    return f"{settings.api.public_base_url.rstrip('/')}{fallback}"


ROUTER_LOCAL_INSTRUCTION = "http://192.168.14.1/instruction"
"""Инструкция, которая лежит на самом роутере.

Адрес локальный и работает только из домашней сети клиента — в этом и смысл:
она не может разойтись с прошивкой и открывается даже когда интернета нет,
а «пропал интернет» — как раз тот случай, ради которого её и открывают.
"""


async def _instruction_url(session: AsyncSession) -> str:
    """Постоянная инструкция: пароль от Wi-Fi, срок, продление, «пропал интернет».

    Она у клиента всегда — кнопкой в «Моём роутере», и ведёт на сам роутер,
    а не на сайт. Это не те же шаги, что при распаковке: те читают один раз,
    пока посылка едет, и живут на витрине (см. `_setup_url`).
    """
    configured = str(
        await settings_service.get_setting(session, "router.instruction_url") or ""
    ).strip()
    return configured or ROUTER_LOCAL_INSTRUCTION


async def _setup_url(session: AsyncSession) -> str:
    """Как подключить роутер — нужна один раз, пока посылка едет.

    Прежнее умолчание вело на сам роутер (`192.168.*`), но кнопка нужна
    раньше: роутера в сети ещё нет вовсе, и такой адрес никуда не ведёт.
    """
    return await _page_url(session, "router.setup_url", "/instruction")


def _order_payload(order: Order, *, instruction_url: str = "") -> dict:
    """Заказ должен приходить сюда с загруженными составом и доставкой:
    ленивая подгрузка в асинхронной сессии — это исключение, а не запрос."""
    return {
        "id": order.id,
        "number": order.public_number,
        "status": str(order.status),
        # Статус словами отдаём отсюда, а не переводим на той стороне: таблица
        # одна (`core/texts.ORDER_STATUS_TITLES`), и вторая, заведённая у бота
        # или в приложении, разошлась бы с ней на первом же новом статусе.
        "status_title": texts.ORDER_STATUS_TITLES.get(order.status, str(order.status)),
        "subtotal": str(order.subtotal),
        "discount": str(order.discount_total),
        "delivery": str(order.delivery_price),
        "total": str(order.total),
        "currency": order.currency,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "items": [
            {"title": item.title, "total": str(item.total_price)} for item in (order.items or [])
        ],
        # Пустая строка, а не «—»: прочерк нужен таблице оператора, где пустая
        # ячейка читается как незагруженная, а карточке клиента он рисовал
        # плашку доставки с одним тире.
        "delivery_summary": order_service.delivery_summary(order.delivery) if order.delivery else "",
        "delivery_price": str(order.delivery.price) if order.delivery else "0.00",
        "awaiting_quote": delivery_service.awaiting_quote(order.delivery),
        "paid": order.paid_at is not None,
        # Заказ ещё ждёт денег за товар — значит, можно дать ссылку. Считаем
        # здесь: признак нужен и списку «Моих заказов», и карточке, а два
        # одинаковых условия в разных местах разъезжаются.
        "payable": order.paid_at is None and order.status in _PAYABLE,
        "delivery_paid": bool(order.delivery and order.delivery.paid_at),
        # Состояние доставки клиенту тоже нужно: по нему бот решает,
        # показывать ли кнопку «Оплатить доставку» — и в карточке, и в списке.
        "delivery_state": delivery_service.state(order.delivery),
        "tracking_number": (order.delivery.tracking_number or "") if order.delivery else "",
        # Инструкция нужна ровно в промежутке «посылка едет» — «роутер ожил»:
        # до отправки читать её нечего, после активации всё уже работает.
        "instruction_url": instruction_url
        if order.status in (OrderStatus.SHIPPED, OrderStatus.DELIVERED)
        else "",
    }


DUPLICATE_WINDOW_SEC = 120
"""Сколько секунд повторный такой же заказ считается тем же самым.

Две минуты: обрыв с ретраем и второе нажатие укладываются в них с запасом,
а человек, решивший купить второй такой же роутер, столько не думает —
он выбирает адрес и телефон заново."""


async def _recent_twin(
    session: AsyncSession, *, user: User, draft: order_service.OrderDraft
) -> Order | None:
    """Только что созданный заказ клиента с тем же составом, если он есть."""
    if not draft.product_id:
        return None

    since = utcnow() - dt.timedelta(seconds=DUPLICATE_WINDOW_SEC)
    candidates = await session.scalars(
        select(Order)
        .where(
            Order.user_id == user.id,
            Order.status.in_((OrderStatus.NEW, OrderStatus.AWAITING_PAYMENT)),
            Order.created_at >= since,
        )
        .order_by(Order.id.desc())
        .limit(5)
        .options(selectinload(Order.items), selectinload(Order.delivery), selectinload(Order.user))
    )
    for order in candidates:
        products = {item.product_id for item in order.items if item.product_id}
        plans = {item.plan_id for item in order.items if item.plan_id}
        if draft.product_id not in products:
            continue
        if draft.plan_id and draft.plan_id not in plans:
            continue
        # Кому и куда — часть заказа, а не подробность. Повтор от обрыва
        # присылает то же самое, а вот второй роутер в подарок родителям
        # уезжает по другому адресу и на другой телефон: вернув на него
        # первый заказ, мы отправили бы обе коробки в одно место, и узнали
        # бы об этом от того, кто ничего не получил.
        if _where_to(order) != _draft_target(draft):
            continue
        return order
    return None


def _draft_target(draft: order_service.OrderDraft) -> tuple[str, str, str]:
    """Кому и куда — по черновику."""
    point = draft.pvz_code or draft.pvz_address if draft.delivery_to_pvz else draft.delivery_address
    return (draft.customer_phone.strip(), draft.customer_city.strip(), (point or "").strip())


def _where_to(order: Order) -> tuple[str, str, str]:
    """То же самое — по уже созданному заказу."""
    delivery = order.delivery
    point = ""
    if delivery is not None:
        point = delivery.pvz_code or delivery.pvz_address or delivery.address or ""
    return ((order.customer_phone or "").strip(), (order.customer_city or "").strip(), point.strip())


async def _alive_pay_url(session: AsyncSession, order: Order) -> str:
    """Ссылка живого счёта по заказу — чтобы повтор не остался без оплаты."""
    payment = await _alive_payment(
        session, purpose=PaymentPurpose.ORDER, amount=order.total, order_id=order.id
    )
    return (payment.confirmation_url or "") if payment else ""


@router.post("/orders")
async def create_order(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Оформление заказа и ссылка на оплату."""
    user = await _user_by_tg(session, payload, create=True)
    if user.is_blocked:
        return {"ok": False, "error": "Заказ оформить нельзя. Напишите в поддержку."}

    draft = _draft(payload)
    if not draft.customer_name or not draft.customer_phone:
        return {"ok": False, "error": "Не хватает имени или телефона."}

    # Тот же заказ, отправленный дважды, — это не две покупки. Так бывает
    # при обрыве связи с ретраем и при двойном нажатии: бот уже защищается,
    # но заказ и счёт — не то место, где стоит полагаться на чужой процесс.
    twin = await _recent_twin(session, user=user, draft=draft)
    if twin is not None:
        log.info("catalog.order_duplicate_ignored", order_id=twin.id, number=twin.public_number)
        return {
            "ok": True,
            "order": _order_payload(twin),
            "pay_url": await _alive_pay_url(session, twin),
            "payment_error": "",
        }

    try:
        order = await order_service.create_order(session, user=user, draft=draft)
    except (order_service.OrderError, promo_service.PromoError) as exc:
        return {"ok": False, "error": str(exc)}

    # Ссылка на оплату — необязательная часть: заказ уже принят, и падать
    # из-за недоступного провайдера нельзя. Не вышло — заказ ждёт оплаты,
    # а зависший платёж уберёт `expire_stale_payments`.
    pay_url = ""
    payment_error = ""
    try:
        payment = await payment_service.start_payment(
            session,
            user=user,
            provider_name=PaymentProviderName.PLATEGA,
            amount=order.total,
            purpose=PaymentPurpose.ORDER,
            description=f"Заказ {order.public_number}",
            order=order,
        )
        pay_url = payment.confirmation_url or ""
    except Exception as exc:  # noqa: BLE001 — причина уже описана человеческим языком
        payment_error = str(exc)
        log.warning("catalog.payment_failed", order_id=order.id, error=payment_error)

    await session.flush()
    # Перечитываем со связями: у только что созданного заказа состав и доставка
    # для ответа не загружены, а тянуть их по одной в асинхронной сессии нельзя.
    saved = await order_service.get_order(session, order.id)
    # Новый заказ заводит себе топик в рабочем чате: оператор видит его
    # на телефоне сразу, не заходя в админку.
    await order_topics.push(session, saved or order, note="◆ Новый заказ")
    return {
        "ok": True,
        "order": _order_payload(saved or order),
        "pay_url": pay_url,
        "payment_error": payment_error,
    }


@router.get("/orders")
async def list_orders(
    tg_id: int, limit: int = 10, session: AsyncSession = Depends(get_session)
) -> dict:
    """Заказы клиента — экран «Мои заказы» в боте."""
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        return {"orders": []}

    found = await session.scalars(
        select(Order)
        .where(Order.user_id == user.id)
        .order_by(Order.id.desc())
        .limit(max(min(limit, 50), 1))
        .options(selectinload(Order.items), selectinload(Order.delivery))
    )
    setup = await _setup_url(session)
    return {"orders": [_order_payload(order, instruction_url=setup) for order in found]}


# --- Управление заказами из админки бота -------------------------------------
#
# Заказов у них нет и быть не может: их продукт продаёт подписку, а не железо
# с посылкой и трек-номером. Поэтому раздел переезжает целиком — список,
# карточка, статусы, доставка и привязка роутера к заказу.

ORDERS_PAGE_SIZE = 30

PAYMENT_LABELS = {
    "pending": "ждёт оплаты",
    "waiting_for_capture": "деньги удержаны",
    "succeeded": "оплачен",
    "canceled": "отменён",
    "failed": "не прошёл",
    "refunded": "возвращён",
    "expired": "просрочен",
}
"""Состояния платежа словами. Оператор читает эту таблицу при разборе
«я оплатил, а заказ висит» — `succeeded` ему в этом не помощник."""


def _manage_order_row(order: Order) -> dict:
    return {
        "id": order.id,
        "number": order.public_number,
        "status": str(order.status),
        "total": str(order.total),
        "customer": order.customer_name or (order.user.display_name if order.user else ""),
        # Телеграм покупателя: имя из доставки тёзок не различает, а связаться
        # с человеком по заказу оператор может только там. Без него из карточки
        # заказа нельзя было ни написать, ни открыть клиента.
        "customer_telegram": order.user.telegram_name if order.user else "",
        "customer_tg_id": (order.user.tg_id or 0) if order.user else 0,
        "phone": order.customer_phone or "",
        "city": order.customer_city or "",
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "paid": order.paid_at is not None,
        "tracking_number": (order.delivery.tracking_number or "") if order.delivery else "",
        # Заказ ждёт, пока оператор назовёт цену доставки. Отдельно от статуса:
        # заказ при этом «Оплачен», и мешать одно с другим нельзя.
        "awaiting_quote": delivery_service.awaiting_quote(order.delivery),
        "delivery_paid": bool(order.delivery and order.delivery.paid_at),
        "delivery_price": str(order.delivery.price) if order.delivery else "0.00",
        "delivery_state": delivery_service.state(order.delivery),
    }


DELIVERY_FILTER_PREFIX = "delivery:"
"""Отбор по состоянию доставки идёт тем же полем формы, что и статус заказа.

Два поля на один выпадающий список оператор бы не стал заполнять, а состояний
всего два стоящих: «не посчитана» и «ждёт оплату». Префикс отличает их
от статусов заказа, значения которых берутся из `OrderStatus`."""


def _delivery_condition(status_filter: str):
    """Условие отбора по доставке или None, если фильтр про статус заказа."""
    if not status_filter.startswith(DELIVERY_FILTER_PREFIX):
        return None
    state = status_filter[len(DELIVERY_FILTER_PREFIX) :]
    if state == delivery_service.NOT_QUOTED:
        return Order.delivery.has(Delivery.quoted_at.is_(None))
    if state == delivery_service.AWAITING_PAYMENT:
        return Order.delivery.has(
            and_(Delivery.quoted_at.is_not(None), Delivery.paid_at.is_(None))
        )
    return None


def _status_condition(status_filter: str):
    """Условие отбора для списка и выгрузки — одно на двоих.

    Раньше фильтр собирался в каждой ручке отдельно, и выгрузка отдавала не то,
    что оператор видел на экране. «Нашёл — выгрузил» держится на том, что
    условие ровно одно.
    """
    if not status_filter:
        return None
    delivery_condition = _delivery_condition(status_filter)
    if delivery_condition is not None:
        return delivery_condition
    if status_filter.startswith(DELIVERY_FILTER_PREFIX):
        # Незнакомое состояние доставки — не повод показать все заказы подряд.
        return Order.id.is_(None)
    return Order.status == status_filter


ORDERS_SORT_COLUMNS = {
    "number": Order.public_number,
    "customer": Order.customer_name,
    "city": Order.customer_city,
    "total": Order.total,
    "status": Order.status,
    "created": Order.created_at,
}
"""По чему сортируется список заказов. Трек-номер лежит в доставке —
его здесь нет намеренно: сортировать по нему незачем, а join ради колонки,
которую разглядывают глазами, лишний."""


@router.get("/manage/orders")
async def manage_orders(
    status_filter: str = Query(default="", alias="status"),
    q: str = "",
    sort: str = "",
    direction: str = Query(default="desc", alias="dir"),
    page: int = 1,
    session: AsyncSession = Depends(get_session),
) -> dict:
    page = max(page, 1)
    query = select(Order).options(selectinload(Order.user), selectinload(Order.delivery))
    counter = select(func.count()).select_from(Order)

    condition = _status_condition(status_filter)
    if condition is not None:
        query = query.where(condition)
        counter = counter.where(condition)
    text = q.strip()
    if text:
        pattern = f"%{text}%"
        search = or_(
            Order.public_number.ilike(pattern),
            Order.customer_name.ilike(pattern),
            Order.customer_phone.ilike(pattern),
            Order.customer_city.ilike(pattern),
        )
        query = query.where(search)
        counter = counter.where(search)

    # Порядок: колонка, выбранная оператором, и номер вторым ключом. Без него
    # заказы с одинаковой суммой переставлялись бы между страницами.
    column = ORDERS_SORT_COLUMNS.get(sort)
    descending = direction != "asc"
    if column is None:
        ordering = (Order.id.desc(),)
    else:
        ordering = (
            column.desc().nullslast() if descending else column.asc().nullslast(),
            Order.id.desc(),
        )

    total = await session.scalar(counter) or 0
    orders = list(
        await session.scalars(
            query.order_by(*ordering)
            .limit(ORDERS_PAGE_SIZE)
            .offset((page - 1) * ORDERS_PAGE_SIZE)
        )
    )
    return {
        "total": total,
        "page": page,
        "pages": max((total + ORDERS_PAGE_SIZE - 1) // ORDERS_PAGE_SIZE, 1),
        "statuses": [str(item) for item in OrderStatus],
        "sort": sort if sort in ORDERS_SORT_COLUMNS else "",
        "dir": "asc" if not descending else "desc",
        # Отбор по доставке тем же списком: оператор ищет «кто не оплатил
        # перевозку» так же, как искал бы статус.
        "delivery_filters": [
            {
                "value": f"{DELIVERY_FILTER_PREFIX}{delivery_service.NOT_QUOTED}",
                "title": texts.DELIVERY_NOT_QUOTED,
            },
            {
                "value": f"{DELIVERY_FILTER_PREFIX}{delivery_service.AWAITING_PAYMENT}",
                "title": texts.DELIVERY_AWAITING_PAYMENT,
            },
        ],
        "orders": [_manage_order_row(order) for order in orders],
    }


ORDERS_CSV_COLUMNS = (
    "Номер",
    "Создан",
    "Статус",
    "Телеграм",
    "Клиент",
    "Телефон",
    "Город",
    "Доставка",
    "Адрес",
    "Трек-номер",
    "Состав",
    "Товары, ₽",
    "Скидка, ₽",
    "Доставка, ₽",
    "Итого, ₽",
    "Оплачен",
    "Отправлен",
    "Доставлен",
    "Комментарий клиента",
    "Заметка оператора",
)


def _csv_moment(value: dt.datetime | None) -> str:
    """Дата для таблицы — в том же часовом поясе, что и на экранах админки."""
    return f"{to_display(value):%d.%m.%Y %H:%M}" if value else ""


def _order_csv_row(order: Order, carriers: dict[DeliveryMethod, str]) -> list[str]:
    delivery = order.delivery
    goods = [item for item in (order.items or []) if item.item_type is not OrderItemType.DELIVERY]
    return [
        order.public_number,
        _csv_moment(order.created_at),
        texts.ORDER_STATUS_TITLES.get(order.status, str(order.status)),
        # Телеграм отдельной колонкой: по нему с покупателем и связываются,
        # а имя из доставки в таблице тёзок не различает.
        order.user.telegram_name if order.user else "",
        order.customer_name or (order.user.display_name if order.user else ""),
        order.customer_phone or "",
        order.customer_city or "",
        # Только перевозчик: адрес идёт своей колонкой, и повторять его здесь
        # значит мешать сортировку по способу доставки.
        carriers.get(delivery.method, str(delivery.method)) if delivery else "",
        (delivery.pvz_address or delivery.address or "") if delivery else "",
        (delivery.tracking_number or "") if delivery else "",
        "; ".join(f"{item.title} × {item.quantity}" for item in goods),
        str(order.subtotal),
        str(order.discount_total),
        str(order.delivery_price),
        str(order.total),
        _csv_moment(order.paid_at),
        _csv_moment(order.shipped_at),
        _csv_moment(order.delivered_at),
        order.comment or "",
        order.admin_note or "",
    ]


@router.get("/manage/orders/export")
async def manage_orders_export(
    status_filter: str = Query(default="", alias="status"),
    q: str = "",
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Выгрузка заказов в CSV — под теми же фильтрами, что и список.

    Отдаём файлом, а не строкой в JSON: выгрузку открывают в таблице, и лишний
    слой кодирования по дороге только ломает переносы строк в адресах.

    Точка с запятой и BOM — ради Excel: с запятой он свалит строку в одну
    ячейку, без BOM покажет кириллицу кракозябрами. Это выгрузка для человека
    с таблицей, а не для другой программы.
    """
    query = (
        select(Order)
        .options(
            selectinload(Order.user), selectinload(Order.delivery), selectinload(Order.items)
        )
        .order_by(Order.id.desc())
    )
    condition = _status_condition(status_filter)
    if condition is not None:
        query = query.where(condition)
    text = q.strip()
    if text:
        pattern = f"%{text}%"
        query = query.where(
            or_(
                Order.public_number.ilike(pattern),
                Order.customer_name.ilike(pattern),
                Order.customer_phone.ilike(pattern),
                Order.customer_city.ilike(pattern),
            )
        )

    # Названия перевозчиков человеческие, а не коды из перечисления:
    # в таблице оператор ищет «СДЭК», а не «cdek».
    carriers = dict(texts.DELIVERY_METHOD_TITLES)

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerow(ORDERS_CSV_COLUMNS)
    count = 0
    for order in await session.scalars(query):
        writer.writerow(_order_csv_row(order, carriers))
        count += 1

    log.info("catalog.orders_exported", count=count, status=status_filter or "все")
    stamp = to_display(utcnow()).strftime("%Y-%m-%d")
    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="orders-{stamp}.csv"'},
    )


async def _order_or_404(session: AsyncSession, order_id: int) -> Order:
    order = await order_service.get_order(session, order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return order


@router.get("/manage/orders/{order_id}")
async def manage_order_card(order_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    order = await _order_or_404(session, order_id)
    payments = list(
        await session.scalars(
            select(Payment).where(Payment.order_id == order.id).order_by(Payment.id.desc())
        )
    )
    devices = list(await session.scalars(select(Device).where(Device.order_id == order.id)))
    free_devices = list(
        await session.scalars(
            select(Device)
            .where(Device.status == DeviceStatus.NEW, Device.order_id.is_(None))
            .order_by(Device.id)
            .limit(50)
        )
    )
    delivery = order.delivery
    return {
        "order": _manage_order_row(order)
        | {
            "subtotal": str(order.subtotal),
            "discount": str(order.discount_total),
            "delivery_price": str(order.delivery_price),
            "comment": order.comment or "",
            "note": order.admin_note or "",
            "cancel_reason": order.cancel_reason or "",
            "paid_at": order.paid_at.isoformat() if order.paid_at else None,
            "shipped_at": order.shipped_at.isoformat() if order.shipped_at else None,
            "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
            # Доставка идёт отдельной строкой ниже; в составе она была вторым
            # разом и читалась как двойной счёт.
            "items": [
                {"title": item.title, "total": str(item.total_price)}
                for item in (order.items or [])
                if item.item_type is not OrderItemType.DELIVERY
            ],
        },
        "delivery": {
            "method": str(delivery.method) if delivery else "",
            "speed": str(delivery.speed) if delivery else "",
            "speed_title": order_service.SPEED_SUMMARY.get(delivery.speed, "") if delivery else "",
            "price": str(delivery.price) if delivery else "0.00",
            "awaiting_quote": delivery_service.awaiting_quote(delivery),
            "paid": bool(delivery and delivery.paid_at),
            "summary": order_service.delivery_summary(delivery),
            "address": (delivery.pvz_address or delivery.address or "") if delivery else "",
            "recipient": delivery.recipient_name if delivery else "",
            "phone": delivery.recipient_phone if delivery else "",
            "tracking_number": (delivery.tracking_number or "") if delivery else "",
            "tracking_url": (delivery.tracking_url or "") if delivery else "",
        },
        "payments": [
            {
                "id": payment.id,
                "provider": str(payment.provider),
                "status": str(payment.status),
                "status_label": PAYMENT_LABELS.get(str(payment.status), str(payment.status)),
                "amount": str(payment.amount),
                "created_at": payment.created_at.isoformat() if payment.created_at else None,
            }
            for payment in payments
        ],
        "devices": [{"id": item.id, "mac": item.mac, "model": item.model or ""} for item in devices],
        "free_devices": [{"mac": item.mac, "model": item.model or ""} for item in free_devices],
        # Все статусы, кроме текущего: оператор должен видеть, куда заказ
        # вообще можно поставить, а не только куда ведёт схема.
        "all_statuses": [str(item) for item in OrderStatus if item is not order.status],
        "next_statuses": [
            str(item) for item in OrderStatus if order_service.can_transition(order.status, item)
        ],
    }


def _status_notice(order: Order, reason: str, *, instruction_url: str = "") -> str:
    """Текст для клиента при смене статуса.

    Отправляет его их бот, а не мы: клиент разговаривает с ним, и сообщение
    от другого бота он в лучшем случае не узнает, а в худшем не получит вовсе.
    Мы только собираем текст — тексты заказов живут у нас.
    """
    template = texts.ORDER_STATUS_TEXTS.get(order.status)
    if template is None:
        return ""
    notice = template.format(number=order.public_number, reason=reason or "").strip()
    delivery = order.delivery
    if order.status is OrderStatus.SHIPPED and delivery and delivery.tracking_number:
        notice += "\n\n" + texts.TRACK_INFO.format(track=delivery.tracking_number)
        if delivery.tracking_url:
            notice += "\n" + delivery.tracking_url
    if order.status is OrderStatus.DELIVERED and instruction_url:
        # Момент, когда человек держит коробку и не знает, что дальше.
        # Запасного адреса тут нет намеренно: `_setup_url` уже возвращает
        # либо настройку оператора, либо адрес из `API_PUBLIC_BASE_URL`,
        # и пустым не бывает. Раньше на этом месте стоял несуществующий
        # `texts.DEFAULT_INSTRUCTION_URL` — он бы уронил ответ, доведись
        # ветке сработать. Лучше пропустить абзац, чем звать по ссылке
        # в никуда.
        notice += "\n\n" + texts.DELIVERY_INSTRUCTION.format(instruction=instruction_url)
    return notice


@router.post("/manage/orders/{order_id}/status")
async def manage_order_status(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    order = await _order_or_404(session, order_id)
    reason = str(payload.get("reason", "")).strip()
    # Оператор переводит заказ куда нужно: схема переходов писана для
    # автоматики, а у него на руках возврат, отказ или закрытый заказ,
    # которого в схеме нет.
    force = bool(payload.get("force"))
    was = str(order.status)
    try:
        order_service.set_status(
            order,
            OrderStatus(str(payload.get("status", ""))),
            reason=reason or None,
            force=force,
        )
    except (order_service.OrderError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    log.info("catalog.order_status_set", order_id=order.id, was=was, now=str(order.status))

    # Отменённый или возвращённый заказ отдаёт промокод обратно — и клиенту,
    # у которого свой предел применений, и общему счётчику кода.
    if order.status in (OrderStatus.CANCELLED, OrderStatus.REFUNDED):
        await promo_service.release_usage(session, order_id=order.id)
    # Оплату переводом или наличными проводит оператор, а подписку заводило
    # только проведение платежа. Без этого клиент, заплативший мимо провайдера,
    # утыкался при активации в «Нет оплаченной подписки».
    if order.status is OrderStatus.PAID:
        await subscription_service.ensure_for_order(session, order)
    await session.flush()
    # Карточка в топике должна догонять любое изменение: оператор нажал
    # кнопку с телефона и смотрит туда же, а не в веб-админку.
    note = f"↻ Статус: {texts.ORDER_STATUS_TITLES.get(order.status, str(order.status))}"
    note += await order_topics.router_still_running(session, order)
    await order_topics.push(session, order, note=note)
    instruction_url = await _setup_url(session)
    return {
        "ok": True,
        "status": str(order.status),
        "tg_id": order.user.tg_id if order.user else None,
        "notice": _status_notice(order, reason, instruction_url=instruction_url),
    }


@router.post("/manage/orders/{order_id}/shipping")
async def manage_order_shipping(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    order = await _order_or_404(session, order_id)
    if order.delivery is None:
        return {"ok": False, "error": "У заказа нет доставки — трек-номеру негде лежать."}

    track = str(payload.get("tracking_number", "")).strip()[:64]
    changed = bool(track) and track != (order.delivery.tracking_number or "")
    order.delivery.tracking_number = track or None
    order.delivery.tracking_url = delivery_service.tracking_url(order.delivery.method, track)
    await order_topics.push(session, order, note=f"▤ Трек-номер: {track or 'снят'}")

    # Текст клиенту собираем мы, отправляет тот, у кого есть токен, — как
    # у статуса и счёта на доставку. Раньше номер уезжал клиенту только
    # приложением к «Заказ отправлен»: перевозчик выдаёт трек когда придётся,
    # и вписанный после отгрузки не доходил вовсе — лежал в карточке заказа
    # и ждал, пока туда заглянут.
    #
    # Снятый номер шлём молча: сообщать «трека больше нет» нечего.
    notice = ""
    if changed:
        notice = texts.TRACK_ASSIGNED.format(number=order.public_number)
        notice += "\n\n" + texts.TRACK_INFO.format(track=track)

    return {
        "ok": True,
        "tracking_url": order.delivery.tracking_url or "",
        "tg_id": order.user.tg_id if order.user else None,
        "notice": notice,
    }


@router.post("/manage/orders/{order_id}/device")
async def manage_order_device(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Привязка MAC к заказу при отгрузке — по нему роутер узнают, когда он
    сам выйдет на связь у клиента."""
    order = await _order_or_404(session, order_id)
    mac = normalize_mac(str(payload.get("mac", "")))
    if not mac:
        return {"ok": False, "error": "Некорректный MAC. Формат: A0:B1:C2:D3:E4:F5"}

    device = await session.scalar(select(Device).where(Device.mac == mac))
    if device is None:
        device = Device(mac=mac, model=str(payload.get("model", "")).strip()[:64], status=DeviceStatus.NEW)
        session.add(device)
        await session.flush()
    elif device.order_id and device.order_id != order.id:
        return {"ok": False, "error": f"MAC {mac} уже привязан к другому заказу."}

    device.order_id = order.id
    device.user_id = order.user_id
    if device.status is DeviceStatus.NEW:
        device.status = DeviceStatus.ASSIGNED
    log.info("catalog.device_attached", order_id=order.id, mac=mac)
    await session.flush()
    await order_topics.push(session, order, note=f"◈ Роутер привязан: {mac}")
    return {"ok": True, "mac": mac}


_CUSTOMER_FIELDS = (
    ("name", "Получатель"),
    ("phone", "Телефон"),
    ("city", "Город"),
    ("address", "Адрес"),
)


@router.post("/manage/orders/{order_id}/customer")
async def manage_order_customer(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Правка данных получателя оператором.

    Клиент ошибается в адресе и телефоне, и до отгрузки это чинится звонком —
    но починить было негде: данные приходили из воронки и дальше только
    показывались. Оператор переписывал их в чате перевозчика, а в заказе
    оставалось старое, и следующая посылка ехала туда же.

    Причина обязательна. Это единственное место, где данные заказа меняются
    задним числом, и через неделю «почему адрес другой» не ответит никто:
    журнала действий в проекте больше нет, его роль играет топик заказа.
    """
    order = await _order_or_404(session, order_id)

    reason = str(payload.get("reason", "")).strip()[:500]
    if not reason:
        return {"ok": False, "error": "Напишите, почему меняете данные."}

    # Проверки те же, что и у клиента в воронке: адрес без дома и телефон
    # не тем форматом одинаково ломают доставку, кто бы их ни вводил.
    cleaned: dict[str, str] = {}
    for field, title in _CUSTOMER_FIELDS:
        raw = str(payload.get(field, "")).strip()
        if not raw:
            continue
        value = _CLEANERS[field](raw)
        if not value:
            return {"ok": False, "error": f"{title}: {_COMPLAINTS[field]}"}
        cleaned[field] = value

    if not cleaned:
        return {"ok": False, "error": "Нечего менять: все поля пустые."}

    delivery = order.delivery
    changes: list[str] = []
    was = {
        "name": order.customer_name,
        "phone": order.customer_phone,
        "city": order.customer_city,
        "address": (delivery.pvz_address or delivery.address or "") if delivery else "",
    }
    for field, title in _CUSTOMER_FIELDS:
        if field in cleaned and cleaned[field] != was[field]:
            changes.append(f"{title}: {was[field] or '—'} → {cleaned[field]}")

    if not changes:
        return {"ok": False, "error": "Данные и так такие же."}

    if "name" in cleaned:
        order.customer_name = cleaned["name"]
    if "phone" in cleaned:
        order.customer_phone = cleaned["phone"]
    if "city" in cleaned:
        order.customer_city = cleaned["city"]

    # У доставки свои поля получателя: по ним печатается накладная, и
    # разойдясь с заказом, они отправили бы посылку по прежнему адресу.
    if delivery is not None:
        if "name" in cleaned:
            delivery.recipient_name = cleaned["name"]
        if "phone" in cleaned:
            delivery.recipient_phone = cleaned["phone"]
        if "city" in cleaned:
            delivery.city = cleaned["city"]
        if "address" in cleaned:
            if delivery.pvz_address:
                delivery.pvz_address = cleaned["address"]
            else:
                delivery.address = cleaned["address"]

    note = "; ".join(changes)
    log.info("catalog.order_customer_edited", order_id=order.id, changes=note, reason=reason)
    await session.flush()
    await order_topics.push(session, order, note=f"✎ Данные изменены: {note}\nПричина: {reason}")
    return {"ok": True, "changes": changes, "reason": reason}


@router.post("/manage/orders/{order_id}/note")
async def manage_order_note(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    # Со связями: карточка для рабочего чата читает состав и клиента, а
    # ленивая подгрузка в асинхронной сессии — это исключение. Заметка из-за
    # неё не сохранялась вовсе: пятисотка откатывала всю транзакцию.
    order = await _order_or_404(session, order_id)
    order.admin_note = str(payload.get("note", "")).strip()[:2000] or None
    await order_topics.push(session, order, note="✎ Заметка изменена")
    return {"ok": True}


PAYMENT_PURPOSE_LABELS = {
    "order": "Заказ",
    "delivery": "Доставка",
    "subscription": "Подписка",
    "renewal": "Продление",
}
"""За что платили. Доставка — второй платёж по тому же заказу, и в списке
её надо отличать от оплаты железа: сверка считает по платежам, а не по заказу."""

PAYMENTS_PAGE_SIZE = 30


@router.get("/manage/payments")
async def manage_payments(
    status_filter: str = Query(default="", alias="status"),
    q: str = "",
    page: int = 1,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Наши платежи: за роутеры и за доставку.

    У бота свой раздел платежей и своя таблица — там подписка для телефона.
    Оплата железа проходит через нас и в его базе не появляется вовсе,
    поэтому оператор искал её там и не находил.
    """
    page = max(page, 1)
    query = select(Payment).options(selectinload(Payment.user), selectinload(Payment.order))
    counter = select(func.count()).select_from(Payment)

    if status_filter:
        query = query.where(Payment.status == status_filter)
        counter = counter.where(Payment.status == status_filter)

    text = q.strip()
    if text:
        pattern = f"%{text}%"
        search = or_(
            Payment.provider_payment_id.ilike(pattern),
            Payment.description.ilike(pattern),
            Payment.order.has(Order.public_number.ilike(pattern)),
            Payment.user.has(User.username.ilike(pattern)),
        )
        if text.lstrip("-").isdigit():
            search = or_(search, Payment.user.has(User.tg_id == int(text)))
        query = query.where(search)
        counter = counter.where(search)

    total = await session.scalar(counter) or 0
    payments = list(
        await session.scalars(
            query.order_by(Payment.id.desc())
            .limit(PAYMENTS_PAGE_SIZE)
            .offset((page - 1) * PAYMENTS_PAGE_SIZE)
        )
    )

    # Итоги — по всем успешным, а не по странице: оператор смотрит на них,
    # чтобы понять, сколько собрали, и «за эту страницу» ответа не даёт.
    earned = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.status == PaymentStatus.SUCCEEDED
        )
    )
    # Сколько в каждом состоянии — для плиток-отборов. По всем платежам, а не
    # по отбору: плитка «Отменено 9» нужна, чтобы увидеть мусор, не ища его.
    counts = {
        str(state): int(number)
        for state, number in await session.execute(
            select(Payment.status, func.count()).group_by(Payment.status)
        )
    }

    return {
        "total": total,
        "page": page,
        "pages": max((total + PAYMENTS_PAGE_SIZE - 1) // PAYMENTS_PAGE_SIZE, 1),
        "earned": str(earned or 0),
        "counts": counts,
        "statuses": [
            {"value": value, "title": title} for value, title in PAYMENT_LABELS.items()
        ],
        "payments": [
            {
                "id": payment.id,
                "provider": str(payment.provider),
                "provider_payment_id": payment.provider_payment_id or "",
                "status": str(payment.status),
                "status_label": PAYMENT_LABELS.get(str(payment.status), str(payment.status)),
                "purpose": str(payment.purpose),
                "purpose_label": PAYMENT_PURPOSE_LABELS.get(
                    str(payment.purpose), str(payment.purpose)
                ),
                "amount": str(payment.amount),
                "currency": payment.currency,
                "description": payment.description or "",
                "order_id": payment.order_id,
                "order_number": payment.order.public_number if payment.order else "",
                "client": payment.user.telegram_name if payment.user else "",
                "client_tg_id": (payment.user.tg_id or 0) if payment.user else 0,
                "created_at": _iso_dt(payment.created_at),
                "paid_at": _iso_dt(payment.paid_at),
            }
            for payment in payments
        ],
    }


@router.post("/manage/payments/{payment_id}/cancel")
async def manage_payment_cancel(
    payment_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Погасить висящий платёж руками.

    Сперва спрашиваем провайдера: клиент мог заплатить минуту назад,
    а уведомление — задержаться. Отменив такой платёж, мы потеряли бы
    оплаченный заказ. Провайдер не ответил — не отменяем и говорим об этом:
    вечно висящий платёж чинится глазами, потерянная оплата — скандалом.
    """
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    if payment.status is not PaymentStatus.PENDING:
        return {"ok": False, "error": "Отменить можно только платёж, который ждёт оплаты."}

    try:
        if await payment_service.sync_pending_payment(session, payment):
            return {
                "ok": False,
                "error": (
                    f"Платёж уже не в ожидании: {PAYMENT_LABELS.get(str(payment.status), payment.status)}. "
                    "Обновите страницу."
                ),
            }
    except Exception as exc:  # noqa: BLE001 — причину показываем оператору
        log.warning("catalog.payment_cancel_check_failed", payment_id=payment.id, error=describe(exc))
        return {"ok": False, "error": f"Провайдер не ответил, платёж не тронут: {exc}"}

    payment.status = PaymentStatus.CANCELED
    payment.error_message = "Отменён оператором"
    log.info("catalog.payment_canceled", payment_id=payment.id)
    return {"ok": True}


DELETABLE_PAYMENT_STATUSES = (PaymentStatus.CANCELED, PaymentStatus.FAILED)
"""Какие платежи можно стереть: только те, по которым денег не было.

Отменённая ссылка на оплату и неудавшаяся попытка — мусор в списке: из-за них
единственный настоящий платёж терялся среди десятка «отменён». Оплаченный,
ждущий и возвращённый не стираются никогда: за ними деньги, чек и сверка
с провайдером. Ссылку на платёж держит только история подписки, и там она
при удалении обнуляется (`ON DELETE SET NULL`), а не роняет удаление."""


@router.post("/manage/payments/{payment_id}/delete")
async def manage_payment_delete(
    payment_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    if payment.status not in DELETABLE_PAYMENT_STATUSES:
        return {"ok": False, "error": "Удалить можно только отменённый или неудавшийся платёж."}
    await session.delete(payment)
    log.info("catalog.payment_deleted", payment_id=payment_id, status=str(payment.status))
    return {"ok": True}


@router.post("/manage/payments/delete-cancelled")
async def manage_payments_delete_cancelled(session: AsyncSession = Depends(get_transaction)) -> dict:
    """Все отменённые и неудавшиеся разом — кнопкой над списком."""
    result = await session.execute(
        delete(Payment).where(Payment.status.in_(DELETABLE_PAYMENT_STATUSES))
    )
    count = result.rowcount or 0
    log.info("catalog.payments_deleted_cancelled", count=count)
    return {"ok": True, "count": count}


DELETABLE_ORDER_STATUSES = (OrderStatus.NEW, OrderStatus.AWAITING_PAYMENT, OrderStatus.CANCELLED)
"""Что можно стереть насовсем.

Только заказы, по которым не было денег: оплаченный заказ — это платёж,
чек и, скорее всего, отгруженное железо. Стерев его, мы потеряем и сверку
с провайдером, и историю клиента, а восстановить будет неоткуда. Ошибочные
и брошенные заказы удаляются, остальные закрываются отменой или возвратом.
"""


@router.post("/manage/orders/{order_id}/delete")
async def manage_order_delete(
    order_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Удаление заказа. Тестовые и брошенные — насовсем, оплаченные — никогда."""
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    if order.paid_at is not None or order.status not in DELETABLE_ORDER_STATUSES:
        return {
            "ok": False,
            "error": (
                "Такой заказ удалить нельзя: по нему были деньги или он уже в работе. "
                "Отмените его или оформите возврат — история останется."
            ),
        }

    # Отказывает только настоящий платёж: по нему есть чек и сверка
    # с провайдером, и стереть его — значит потерять ответ на вопрос,
    # откуда взялись деньги. Возврат тоже считается: он про те же деньги.
    settled = await session.scalar(
        select(func.count())
        .select_from(Payment)
        .where(
            Payment.order_id == order.id,
            Payment.status.in_((PaymentStatus.SUCCEEDED, PaymentStatus.REFUNDED)),
        )
    )
    if settled:
        return {
            "ok": False,
            "error": (
                "По заказу проходил платёж — удалять нельзя: пропадёт сверка "
                "с провайдером. Отмените заказ, история останется."
            ),
        }

    # Ссылки на оплату, по которым никто не заплатил, уходят вместе с заказом.
    # Раньше они запрещали удаление, и брошенный заказ со сгоревшей ссылкой
    # стереть было нельзя вовсе — а сверять по нему нечего.
    await session.execute(delete(Payment).where(Payment.order_id == order.id))

    # Роутер со склада не должен уехать вместе с заказом: он вещь, а не запись.
    await session.execute(
        update(Device).where(Device.order_id == order.id).values(order_id=None)
    )
    number = order.public_number
    await session.delete(order)
    log.info("catalog.order_deleted", order_id=order_id, number=number)
    return {"ok": True, "number": number}


# --- Топики заказов в рабочем чате -------------------------------------------
#
# Оператор работает с телефона: топик на заказ, кнопки под карточкой, ввод —
# обычным ответом в чат. Отправляет бот (токен только у него), карточку
# собираем мы — она должна быть одна и та же в первом сообщении и после
# каждого нажатия.


@router.get("/manage/order-topics")
async def manage_order_topics(session: AsyncSession = Depends(get_session)) -> dict:
    """Куда уходят карточки заказов. Пусто — возможность выключена."""
    return {
        "ok": True,
        "chat_id": await settings_service.get_str(session, order_topics.CHAT_SETTING),
    }


@router.post("/manage/order-topics")
async def manage_order_topics_save(
    payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Задаёт рабочий чат. Пустое значение выключает топики.

    Проверяем, что это число: адрес чата с топиками отрицательный
    и длинный (`-1001234567890`), и `@имя` вместо него Telegram не примет —
    отказ вылез бы у бота через десять секунд и в чужом логе.
    """
    raw = str(payload.get("chat_id", "")).strip()
    if raw:
        try:
            int(raw)
        except ValueError:
            return {
                "ok": False,
                "error": (
                    "Адрес чата — число вида -1001234567890. Узнать его можно, "
                    "переслав любое сообщение из чата боту @userinfobot."
                ),
            }
    await settings_service.set_setting(session, order_topics.CHAT_SETTING, raw)
    log.info("catalog.order_topics_chat_set", chat_id=raw or "выключено")
    return {"ok": True}


@router.get("/manage/orders/{order_id}/topic-card")
async def manage_order_topic_card(
    order_id: int, session: AsyncSession = Depends(get_session)
) -> dict:
    """Свежая карточка заказа: текст и кнопки. Бот перерисовывает ею сообщение
    после каждого действия — иначе оператор жмёт по устаревшему экрану."""
    order = await _order_or_404(session, order_id)
    return {"ok": True, **await order_topics.card(session, order)}


@router.post("/manage/orders/{order_id}/topic")
async def manage_order_topic_push(
    order_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Отправить заказ в рабочий чат сейчас — для заказов, оформленных
    до появления топиков, и когда чат завели позже."""
    order = await _order_or_404(session, order_id)
    queued = await order_topics.push(session, order, note="↻ По запросу оператора")
    if queued is None:
        return {
            "ok": False,
            "error": (
                "Рабочий чат не задан: укажите его в настройке "
                f"«{order_topics.CHAT_SETTING}»."
            ),
        }
    return {"ok": True}


# --- Настройки доставки ------------------------------------------------------


@router.post("/manage/orders/{order_id}/delivery-quote")
async def manage_delivery_quote(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Оператор называет цену доставки — клиенту уходит счёт на неё.

    Второй платёж по тому же заказу, а не пересчёт первого: роутер и подписку
    клиент уже оплатил, и трогать оплаченную сумму нельзя — сверка и возвраты
    считают по платежам, а не по тому, что сейчас написано в заказе.

    Ноль — законная цена: доставку можно и подарить. Отличает «бесплатно»
    от «ещё не считали» отметка `quoted_at`, а не сама сумма.
    """
    order = await _order_or_404(session, order_id)

    price = _decimal(payload.get("price"), "0")
    if price < 0:
        return {"ok": False, "error": "Цена доставки не может быть отрицательной."}

    # Перевозчика выбирает оператор здесь же: он зависит от города, веса
    # и действующего договора, и клиент этой развилки не видел вовсе.
    raw_method = str(payload.get("method", "")).strip()
    method: DeliveryMethod | None = None
    if raw_method:
        try:
            method = DeliveryMethod(raw_method)
        except ValueError:
            return {"ok": False, "error": "Неизвестный перевозчик."}
        if method not in OFFERED_DELIVERY_METHODS:
            return {"ok": False, "error": "Этим перевозчиком мы больше не отправляем."}

    speed = delivery_service.parse_speed(str(payload.get("speed", "")))

    if order.delivery is None:
        # Доставки у заказа может не быть вовсе: старые заказы, оформленные
        # до выбора скорости, и те, где бот её не прислал. Отказывать здесь
        # нельзя — посылку всё равно отправлять, и цену за неё берут тут же.
        delivery_service.attach_delivery(
            session,
            order,
            speed=speed or DeliverySpeed.WEEKLY,
            method=method or DeliveryMethod.CDEK,
            city=order.customer_city,
            recipient_name=order.customer_name,
            recipient_phone=order.customer_phone,
        )
    else:
        if method is not None:
            order.delivery.method = method
        if speed is not None:
            order.delivery.speed = speed

    delivery_service.set_quote(order.delivery, price)
    days = str(payload.get("days", "")).strip()[:40]

    # Пересчёт гасит прежний счёт. Ссылка на него уже у клиента в переписке,
    # и открыв её, он заплатит старую сумму: доставка отмечалась оплаченной,
    # посылка уезжала, а разницы недоставало. Погасить ссылку у провайдера
    # нечем, поэтому вторая половина защиты стоит в разборе колбэка — он
    # сверяет сумму с нынешней ценой.
    #
    # Счёт на ту же сумму не гасим, а переиспользуем: оператор мог менять
    # перевозчика или срок, не трогая цену, и выдавать клиенту вторую
    # живую ссылку на те же деньги незачем.
    stale = await session.scalars(
        select(Payment).where(
            Payment.order_id == order.id,
            Payment.purpose == PaymentPurpose.DELIVERY,
            Payment.status == PaymentStatus.PENDING,
            Payment.amount != price,
        )
    )
    for outdated in stale:
        outdated.status = PaymentStatus.CANCELED
        outdated.error_message = "Цена доставки пересчитана"
        log.info(
            "catalog.delivery_invoice_cancelled",
            order_id=order.id,
            payment_id=outdated.id,
            was=str(outdated.amount),
            now=str(price),
        )

    pay_url = ""
    if price > 0 and order.user is not None:
        alive = await _alive_payment(
            session, purpose=PaymentPurpose.DELIVERY, amount=price, order_id=order.id
        )
        if alive is not None:
            pay_url = alive.confirmation_url or ""
        try:
            if alive is None:
                payment = await payment_service.start_payment(
                    session,
                    user=order.user,
                    provider_name=PaymentProviderName.PLATEGA,
                    amount=price,
                    purpose=PaymentPurpose.DELIVERY,
                    description=f"Доставка по заказу {order.public_number}",
                    order=order,
                )
                pay_url = payment.confirmation_url or ""
        except Exception as exc:  # noqa: BLE001 — причина уже написана для человека
            log.warning("catalog.delivery_payment_failed", order_id=order.id, error=describe(exc))
            return {"ok": False, "error": f"Счёт выставить не вышло: {exc}"}
    elif price == 0:
        # Дарёную доставку платить не за что — отмечаем оплаченной сразу,
        # иначе заказ навсегда останется «ждёт оплаты доставки».
        order.delivery.paid_at = utcnow()

    notice = texts.DELIVERY_QUOTE.format(
        number=order.public_number,
        price=f"{price:.2f}".rstrip("0").rstrip("."),
        days=days or "уточним при отправке",
    ) if price > 0 else texts.DELIVERY_FREE.format(number=order.public_number)

    log.info(
        "catalog.delivery_quoted", order_id=order.id, price=str(price), has_link=bool(pay_url)
    )
    await session.flush()
    await order_topics.push(session, order, note=f"₽ Доставка: {price} ₽")
    return {
        "ok": True,
        "price": str(price),
        "pay_url": pay_url,
        "tg_id": order.user.tg_id if order.user else None,
        "notice": notice,
    }


@router.get("/orders/{order_id}")
async def order_card(
    order_id: int, tg_id: int, session: AsyncSession = Depends(get_session)
) -> dict:
    """Карточка заказа. `tg_id` обязателен: по одному номеру заказа нельзя
    показывать чужую доставку с адресом и телефоном."""
    order = await order_service.get_order(session, order_id)
    if order is None or order.user is None or order.user.tg_id != tg_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    setup = await _setup_url(session)
    return {
        "order": _order_payload(order, instruction_url=setup),
        "cancellable": order.status in _CANCELLABLE,
    }


_PAYABLE = (OrderStatus.NEW, OrderStatus.AWAITING_PAYMENT)
"""Когда заказ ещё ждёт оплаты товара. Дальше по цепочке деньги уже приняты,
и вторая ссылка означала бы вторую оплату того же."""


@router.post("/orders/{order_id}/payment")
async def order_payment_link(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Свежая ссылка на оплату заказа — по кнопке клиента.

    Нужна в двух случаях, и оба обычные. Первый: при оформлении провайдер
    не ответил, и заказ принят без ссылки — раньше это был тупик, клиенту
    оставалось только ждать, пока с ним свяжутся. Второй: ссылка живёт
    пятнадцать минут, а клиент вернулся к заказу через час.

    Живой неоплаченный счёт на ту же сумму переиспользуется: кнопку жмут
    по нескольку раз, и каждое нажатие заводило бы свой счёт — это и мусор
    в платежах, и настоящая возможность заплатить дважды.
    """
    order = await order_service.get_order(session, order_id)
    tg_id = _int(payload.get("tg_id"))
    if order is None or order.user is None or order.user.tg_id != tg_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    if order.paid_at is not None:
        return {"ok": False, "error": "Этот заказ уже оплачен."}
    if order.status not in _PAYABLE:
        return {"ok": False, "error": "Этот заказ уже нельзя оплатить — напишите в поддержку."}
    if order.total <= 0:
        return {"ok": False, "error": "По этому заказу платить нечего."}

    alive = await _alive_payment(
        session, purpose=PaymentPurpose.ORDER, amount=order.total, order_id=order.id
    )
    if alive is not None:
        log.info("catalog.order_link_reused", order_id=order.id, payment_id=alive.id)
        return {"ok": True, "pay_url": alive.confirmation_url or "", "price": str(order.total)}

    try:
        payment = await payment_service.start_payment(
            session,
            user=order.user,
            provider_name=PaymentProviderName.PLATEGA,
            amount=order.total,
            purpose=PaymentPurpose.ORDER,
            description=f"Заказ {order.public_number}",
            order=order,
        )
    except Exception as exc:  # noqa: BLE001 — причина уже написана для человека
        log.warning("catalog.order_link_failed", order_id=order.id, error=describe(exc))
        return {"ok": False, "error": f"Оплата сейчас недоступна: {exc}"}

    return {"ok": True, "pay_url": payment.confirmation_url or "", "price": str(order.total)}


@router.post("/orders/{order_id}/delivery-payment")
async def delivery_payment_link(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Свежая ссылка на оплату доставки — по кнопке клиента.

    Ссылка PLATEGA живёт пятнадцать минут, поэтому выданная вместе со счётом
    к вечеру уже мертва. Класть её в напоминание бессмысленно: клиент нажмёт
    и упрётся в «срок истёк». Живую выдаём тогда, когда он сам готов платить.

    `tg_id` обязателен: по одному номеру заказа нельзя выставлять счёт
    чужому человеку.
    """
    order = await order_service.get_order(session, order_id)
    tg_id = _int(payload.get("tg_id"))
    if order is None or order.user is None or order.user.tg_id != tg_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    delivery = order.delivery
    if delivery is None or delivery.quoted_at is None:
        return {"ok": False, "error": "Стоимость доставки ещё не посчитана."}
    if delivery.paid_at is not None:
        return {"ok": False, "error": "Доставка по этому заказу уже оплачена."}
    if delivery.price <= 0:
        return {"ok": False, "error": "Доставка по этому заказу бесплатная."}

    alive = await _alive_payment(
        session,
        purpose=PaymentPurpose.DELIVERY,
        amount=delivery.price,
        order_id=order.id,
    )
    if alive is not None:
        log.info("catalog.delivery_link_reused", order_id=order.id, payment_id=alive.id)
        return {"ok": True, "pay_url": alive.confirmation_url or "", "price": str(delivery.price)}

    try:
        payment = await payment_service.start_payment(
            session,
            user=order.user,
            provider_name=PaymentProviderName.PLATEGA,
            amount=delivery.price,
            purpose=PaymentPurpose.DELIVERY,
            description=f"Доставка по заказу {order.public_number}",
            order=order,
        )
    except Exception as exc:  # noqa: BLE001 — причина уже написана для человека
        log.warning("catalog.delivery_link_failed", order_id=order.id, error=describe(exc))
        return {"ok": False, "error": f"Оплата сейчас недоступна: {exc}"}

    return {"ok": True, "pay_url": payment.confirmation_url or "", "price": str(delivery.price)}


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    order = await order_service.get_order(session, order_id)
    tg_id = _int(payload.get("tg_id"))
    if order is None or order.user is None or order.user.tg_id != tg_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    if order.status not in _CANCELLABLE:
        return {"ok": False, "error": "Такой заказ отменяет только поддержка."}

    order_service.set_status(order, OrderStatus.CANCELLED, reason="Отменён клиентом в боте")
    # Свой счёт закрываем сразу. У провайдера метода отмены нет — только
    # возврат, — но живой счёт у нас переиспользует кнопка «Оплатить заказ»
    # и опрашивает воркер, то есть отменённый заказ продолжает ждать денег.
    await session.execute(
        update(Payment)
        .where(Payment.order_id == order.id, Payment.status == PaymentStatus.PENDING)
        .values(status=PaymentStatus.CANCELED, error_message="Заказ отменён клиентом")
    )
    # Промокод возвращается клиенту: он им не воспользовался.
    await promo_service.release_usage(session, order_id=order.id)
    log.info("catalog.order_cancelled", order_id=order.id, number=order.public_number)
    return {"ok": True}


# ── Промокоды каталога ────────────────────────────────────────────────────────
#
# Скидки на железо — наши: цену заказа считаем мы, и промокод участвует в этом
# расчёте. У бота свои промокоды, на подписку, и это разные вещи: один даёт
# скидку на роутер в посылке, другой — дни к сроку.
#
# Раздел удалён вместе с нашей админкой, и с тех пор промокод в боте применялся,
# а завести его можно было только запросом в базу.


def _promo_row(promo: PromoCode) -> dict:
    return {
        "id": promo.id,
        "code": promo.code,
        "description": promo.description,
        "discount_type": str(promo.discount_type),
        "value": str(promo.value),
        "max_uses": promo.max_uses,
        "used_count": promo.used_count,
        "per_user_limit": promo.per_user_limit,
        "min_amount": str(promo.min_amount),
        "valid_until": promo.valid_until.isoformat() if promo.valid_until else None,
        "new_clients_only": promo.new_clients_only,
        "is_active": promo.is_active,
    }


@router.get("/manage/promos")
async def manage_promos(session: AsyncSession = Depends(get_session)) -> dict:
    """Промокоды каталога: список для страницы в админке."""
    promos = await session.scalars(select(PromoCode).order_by(PromoCode.id.desc()))
    return {"promos": [_promo_row(promo) for promo in promos]}


@router.post("/manage/promos")
async def manage_promo_create(
    payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Заводит промокод. Код нормализуется — сравнение идёт по верхнему регистру."""
    code = str(payload.get("code") or "").strip().upper()
    if not code or len(code) > 32:
        return {"ok": False, "error": "Код нужен, не длиннее 32 символов."}
    if not code.replace("-", "").replace("_", "").isalnum():
        return {"ok": False, "error": "В коде только латиница, цифры, дефис и подчёркивание."}
    if await session.scalar(select(PromoCode.id).where(PromoCode.code == code)):
        return {"ok": False, "error": "Такой код уже есть."}

    discount_type = str(payload.get("discount_type") or "percent")
    if discount_type not in (PromoDiscountType.PERCENT, PromoDiscountType.FIXED):
        return {"ok": False, "error": "Тип скидки — процент или рубли."}
    try:
        value = Decimal(str(payload.get("value") or "0")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return {"ok": False, "error": "Размер скидки — число."}
    if value <= 0:
        return {"ok": False, "error": "Скидка должна быть больше нуля."}
    if discount_type == PromoDiscountType.PERCENT and value > 100:
        return {"ok": False, "error": "Процент не может быть больше 100."}

    def _int(key: str, default: int) -> int:
        try:
            return max(0, int(payload.get(key, default)))
        except (TypeError, ValueError):
            return default

    valid_until = None
    raw_until = str(payload.get("valid_until") or "").strip()
    if raw_until:
        try:
            valid_until = dt.datetime.fromisoformat(raw_until).replace(tzinfo=dt.UTC)
        except ValueError:
            return {"ok": False, "error": "Дата окончания — в виде ГГГГ-ММ-ДД."}

    session.add(
        PromoCode(
            code=code,
            description=str(payload.get("description") or "")[:255],
            discount_type=PromoDiscountType(discount_type),
            value=value,
            max_uses=_int("max_uses", 0),
            per_user_limit=_int("per_user_limit", 1),
            min_amount=Decimal(str(payload.get("min_amount") or "0")).quantize(Decimal("0.01")),
            valid_until=valid_until,
            new_clients_only=bool(payload.get("new_clients_only")),
        )
    )
    log.info("catalog.promo_created", code=code)
    return {"ok": True}


@router.post("/manage/promos/{promo_id}/toggle")
async def manage_promo_toggle(
    promo_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Включает и выключает код. Удаление отдельно: у кода есть история
    применений, и снять его с продажи чаще нужно временно."""
    promo = await session.get(PromoCode, promo_id)
    if promo is None:
        raise HTTPException(status_code=404, detail="Промокод не найден")
    promo.is_active = not promo.is_active
    return {"ok": True, "is_active": promo.is_active}


@router.post("/manage/promos/{promo_id}/delete")
async def manage_promo_delete(
    promo_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Удаляет код вместе с историей применений.

    Использованный код удалять не даём: на него ссылаются заказы, и «почему
    здесь скидка» после удаления не восстановить.
    """
    promo = await session.get(PromoCode, promo_id)
    if promo is None:
        raise HTTPException(status_code=404, detail="Промокод не найден")
    if promo.used_count:
        return {"ok": False, "error": "Код уже применяли — его можно только выключить."}
    await session.delete(promo)
    return {"ok": True}
