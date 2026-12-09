"""Парк роутеров наружу — для вкладки «Роутеры» в админке бота.

Бот и его админка живут отдельным процессом на хосте, со своим venv и без
драйвера Postgres, а наша база наружу не опубликована. Поэтому данные отдаются
по HTTP, а не запросом в базу: это единственный способ, которым тот процесс
вообще может нас спросить.

Действия — опрос, активация, продление, привязка клиента — тоже здесь, а не
у них: туннель к роутеру держит наш контейнер `frpc`, и дотянуться до него
может только процесс в нашей сети. Их админка эти ручки вызывает.

Консоль тоже здесь: у нас она разовыми командами, а не сессией, поэтому
переносится обычной ручкой. Не переехало только проксирование панели LuCI —
там переписывание ссылок и куки, это отдельный слой.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import secrets
import time

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.deps import get_session, get_transaction
from api.service_auth import require_token
from core import texts
from core.config import settings
from core.dates import ensure_utc, utcnow
from core.enums import DeviceStatus
from core.errors import describe
from core.models import (
    Device,
    DeviceEvent,
    DomainBuild,
    DomainSource,
    FirmwareRelease,
    ListKind,
    ManualList,
    ManualListRevision,
    Order,
    RouterReview,
    User,
)
from core.security import normalize_mac
from core.services import (
    activation,
    domain_lists,
    firmware,
    object_storage,
    panel_ticket,
    remnawave,
    router_shell,
    settings_service,
    terminal_ticket,
)
from core.services import routers as routers_service
from core.services import subscriptions as subscription_service
from core.services.frp import RouterApi

log = structlog.get_logger("api.fleet")

router = APIRouter(prefix="/api/v1/fleet", tags=["fleet"], include_in_schema=False)


SUBSCRIPTION_LABELS = {
    "pending": "оплачена, ждёт роутера",
    "active": "активна",
    "grace": "льготный период",
    "expired": "истекла",
    "cancelled": "отменена",
}
"""Человеческие названия состояний. Переводим здесь, а не в каждом шаблоне:
иначе `active` рано или поздно вылезет оператору — так и вышло."""

DEVICE_LABELS = {
    "new": "на складе",
    "assigned": "отгружен клиенту",
    "active": "работает",
    # «Отвязан», а не «изъят»: состояние ставит кнопка «Отвязать клиента», а
    # роутер при этом остаётся у человека. На складской вкладке их админки то
    # же состояние называется «Отвязано» — одно и то же в двух вкладках одной
    # панели не должно читаться как два разных.
    "revoked": "отвязан от клиента",
    "blocked": "заблокирован",
}


def _label(value: str, labels: dict[str, str]) -> str:
    return labels.get(value, value)


def _elsewhere(subscription, device: Device) -> bool:
    """Подписка клиента лежит на другом его роутере.

    Не то же, что «не на этом»: у оплаченной, но не активированной подписки
    роутера нет вовсе — она ждёт первого выхода на связь. Между отгрузкой
    и активацией страница писала «оплачена, ждёт роутера · на другом роутере»,
    и оператор шёл искать несуществующий второй роутер.

    В строке таблицы это больше не показывается: подписка одна на роутер,
    и чужая в этой строке читалась как «этот роутер оплачен». Осталось
    отбором — найти роутер, который молча не активировался, иначе нечем.
    """
    return bool(
        subscription
        and subscription.device_id is not None
        and subscription.device_id != device.id
    )


def _own_subscription(subscription, device: Device):
    """Подписка **этого** роутера, а не любая подписка его владельца.

    Подписка привязана к устройству: одна подписка — один роутер. Взяв
    подписку клиента, страница писала у второго роутера «активна» и мелким
    шрифтом «на другом роутере» — оператор читал это как «оплачен» и шёл
    разбираться, почему на нём нет доступа.

    Оплаченная, но ещё не активированная подписка роутера не имеет вовсе
    (`device_id` пуст) — её показываем: это будущая подписка именно этого
    роутера, и между отгрузкой и первым выходом на связь других кандидатов нет.
    """
    if subscription is None or _elsewhere(subscription, device):
        return None
    return subscription


def _matches_link(device: Device, link: str, *, now: dt.datetime) -> bool:
    if not link:
        return True
    online = device.frp_online or device.is_online(
        threshold_min=settings.subscription.heartbeat_offline_min, now=now
    )
    return online is (link == "online")


def _sort_key(device: Device, sort: str, subs: dict, *, now: dt.datetime):
    """Ключ сортировки для колонок, которых нет в базе.

    Всегда кортеж с признаком «пусто» первым числом: у роутера без клиента
    сравнивать нечего, а `None` рядом со строкой роняет сортировку целиком.
    Пустые уходят вниз при любом направлении — так же, как `nullslast` в SQL.
    """
    if sort == "link":
        online = device.frp_online or device.is_online(
            threshold_min=settings.subscription.heartbeat_offline_min, now=now
        )
        return (0, 1 if online else 0)
    if sort == "sub":
        subscription = subs.get(device.id)
        if subscription is None:
            return (1, "")
        return (0, str(subscription.status))
    name = device.user.telegram_name if device.user else ""
    return (0, name.lower()) if name else (1, "")


def _matches_sub(
    device: Device, sub: str, subs: dict, client_subs: dict, *, now: dt.datetime
) -> bool:
    """Подписка глазами оператора.

    `subs` — своя подписка роутера, `client_subs` — подписка его владельца,
    если своей нет. «Нет» и «на другом роутере» — разные беды: в первом случае
    клиент не платил, во втором заплатил, но роутер этот срок не получил.
    Второй случай — молча не активировавшийся роутер, и найти его больше нечем.
    """
    if not sub:
        return True
    own = subs.get(device.id)
    if sub == "none":
        return own is None
    if sub == "elsewhere":
        # Своей нет, а у клиента есть и лежит на другом его роутере. Оплаченная,
        # но не активированная сюда не попадает: у неё роутера нет вовсе
        # (`device_id` пуст), и звать её «на другом роутере» — врать оператору.
        other = client_subs.get(device.id)
        return own is None and other is not None and other.device_id is not None
    if own is None:
        return False
    if sub == "active":
        return True
    if sub == "expiring":
        expires = own.expires_at
        return bool(expires and now <= expires <= now + dt.timedelta(days=EXPIRING_SOON_DAYS))
    return True


_MAC_SEPARATORS = re.compile(r"[\s:.\-]+")
"""Разделители, которыми MAC пишут в разных местах.

У нас он хранится через двоеточия, в панели живёт двумя видами: через дефис
у ручных активаций (`f8-5e-3c-92-c0-22`) и слитно у клиентских
(`tg614685408_d40dab283b80`). Оператор копирует строку из панели и ищет ею
роутер здесь — и не находил, потому что сравнивали посимвольно.
"""


def _mac_condition(text: str):
    """Условие поиска по MAC, каким бы способом его ни записали.

    Хвост после подчёркивания — чтобы находилось и по целому имени клиентской
    учётки (`tg614685408_d40dab283b80`): MAC в наших именах всегда последний,
    а сам он подчёркиваний не содержит.
    """
    bare = _MAC_SEPARATORS.sub("", text).rsplit("_", 1)[-1]
    if not bare:
        return None
    return func.replace(Device.mac, ":", "").ilike(f"%{bare}%")


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def _days_left(expires_at: dt.datetime | None, *, now: dt.datetime) -> int | None:
    """Сколько полных суток осталось до конца подписки.

    Ноль — кончается сегодня, отрицательное — уже кончилась, None — срока
    нет вовсе. Считаем здесь, а не в шаблоне: даты Jinja не вычитает,
    а «до 2026-11-07» оператору приходится пересчитывать в уме — ровно
    это число и нужно, чтобы решить, звонить ли клиенту.
    """
    if expires_at is None:
        return None
    # Часть драйверов отдаёт дату без пояса — сравнение с «сейчас» на такой падает.
    return (ensure_utc(expires_at) - now).days


ROUTERS_PAGE_SIZE = 50
"""Столько же, сколько на складе. Пока роутеров пять, страница не нужна;
на первой партии список без неё станет нечитаемым, а ручка — тяжёлой:
на каждый роутер идёт отдельный запрос за подпиской."""

ROUTERS_PAGE_SIZES = (25, 50, 100, 200)
"""Из чего оператор выбирает размер страницы. Список закрытый: иначе
`per_page=100000` в адресе вернёт нас к тому, ради чего заводилась страница."""

EXPIRING_SOON_DAYS = 7
"""«Истекает» — сколько дней до конца подписки считать поводом позвонить."""

CARD_EVENTS = 10
"""Столько строк журнала показывает карточка. Остальное — на своей странице:
за месяц у роутера их набегают сотни, и карточка становилась лентой."""

EVENTS_PAGE_SIZE = 100
EVENTS_RETENTION_DAYS = 60
"""Дольше журнал не держим. «Показан пароль root» за прошлый квартал не нужен
никому, а таблица растёт с каждой командой и каждым обходом парка."""


SORT_COLUMNS = {
    "mac": Device.mac,
    "model": Device.model,
    "clients": Device.clients_wifi + Device.clients_dhcp,
    "cpu": Device.cpu_pct,
    "ram": Device.ram_pct,
    "uptime": Device.uptime_sec,
    "rx": Device.rx_bytes,
    "wan": Device.last_wan_ip,
    "tunnel": Device.frp_visitor_port,
}
"""Колонки, по которым сортирует база. Их большинство, и это важно:
сортировка в SQL позволяет отдать одну страницу, не читая парк целиком."""

PYTHON_SORTS = ("link", "sub", "client")
"""Колонки, которых в базе нет.

Связь складывается из флага туннеля и свежести последнего ответа, подписка
лежит в другой таблице и спрашивается по клиенту, а телеграм клиента —
свойство модели, а не колонка. По ним сортируем после выборки, тем же
путём, что и фильтруем, — и так же читая парк целиком."""


@router.get("/routers", dependencies=[Depends(require_token)])
async def list_routers(
    session: AsyncSession = Depends(get_session),
    q: str = Query("", max_length=120),
    link: str = Query("", pattern="^(online|offline)?$"),
    client: str = Query("", pattern="^(with|without)?$"),
    tg_id: int = Query(0, ge=0),
    sub: str = Query("", pattern="^(active|none|expiring|elsewhere)?$"),
    state: str = Query("", max_length=16),
    model: str = Query("", max_length=120),
    sort: str = Query("", max_length=16),
    direction: str = Query("desc", alias="dir", pattern="^(asc|desc)?$"),
    page: int = Query(1, ge=1),
    per_page: int = Query(ROUTERS_PAGE_SIZE),
) -> dict:
    """Список роутеров с показаниями и владельцем.

    Фильтры считаются в SQL, а не по загруженному списку: иначе страница
    на пятьдесят строк тянула бы весь парк и спрашивала подписку по каждому.

    Связь и подписка — исключения: связь складывается из флага туннеля
    и свежести последнего ответа, а подписка лежит отдельной таблицей и
    спрашивается по клиенту. И то и другое считается в Python, поэтому по ним
    фильтруем после выборки. Счётчики сверху считаем по всему парку — им
    фильтр не нужен, они про парк целиком.
    """
    now = utcnow()
    size = per_page if per_page in ROUTERS_PAGE_SIZES else ROUTERS_PAGE_SIZE

    conditions = []
    text = q.strip()
    if text:
        like = f"%{text}%"
        parts = [Device.mac.ilike(like), Device.model.ilike(like)]
        bare = _mac_condition(text)
        if bare is not None:
            parts.append(bare)
        conditions.append(or_(*parts))
    if tg_id:
        # Поиск по владельцу: боту поддержки нужен роутер конкретного
        # клиента, а он знает только Telegram-ID. По MAC и модели, как
        # ищет q, этого не сделать.
        conditions.append(Device.user.has(User.tg_id == tg_id))
    if client == "with":
        conditions.append(Device.user_id.is_not(None))
    elif client == "without":
        conditions.append(Device.user_id.is_(None))
    if state:
        try:
            conditions.append(Device.status == DeviceStatus(state))
        except ValueError:
            # Состояние из чужого адреса: показываем парк целиком, а не пустоту,
            # иначе опечатка в ссылке читается как «роутеров нет».
            log.info("fleet.unknown_state_filter", state=state)
    if model.strip():
        conditions.append(Device.model == model.strip())

    descending = direction != "asc"
    statement = select(Device).options(selectinload(Device.user))
    column = SORT_COLUMNS.get(sort)
    if column is not None:
        # Пустые показания — в конец при любом направлении: роутер, который
        # ни разу не отвечал, не должен занимать верх списка, отсортированного
        # по загрузке. Номер вторым ключом, иначе одинаковые значения
        # переставляются между страницами и строки задваиваются.
        order = column.desc().nullslast() if descending else column.asc().nullslast()
        statement = statement.order_by(order, Device.id.desc())
    else:
        statement = statement.order_by(Device.id.desc())
    if conditions:
        statement = statement.where(*conditions)

    # Фильтры по связи и подписке не ложатся в SQL, поэтому при них берём
    # выборку целиком и режем на страницы уже после. На парке в тысячи это
    # стоило бы дорого, но такие фильтры и нужны, чтобы найти единицы:
    # молчащие роутеры и тех, у кого кончается срок.
    in_python = bool(link or sub or sort in PYTHON_SORTS)
    if not in_python:
        total = await session.scalar(
            select(func.count()).select_from(statement.subquery())
        ) or 0
        statement = statement.limit(size).offset((page - 1) * size)

    devices = list(await session.scalars(statement))

    # Подписку спрашиваем один раз на роутер и держим здесь: она нужна и
    # фильтру, и строке таблицы, а второй запрос за тем же — лишний круг.
    # Одна подписка — один роутер: спрашиваем по устройству, а не по клиенту.
    # `get_current` отвечает про клиента, и у владельца двух роутеров отдавал
    # обоим одну и ту же подписку — второй выглядел оплаченным, хотя доступа
    # на нём не было.
    subs = {device.id: await subscription_service.get_for_device(session, device.id) for device in devices}

    # Подписка клиента отдельно и только для тех роутеров, у которых своей нет:
    # ею объясняется «нет» в строке (оплачена, но ждёт активации — или ушла
    # на другой роутер) и по ней работает отбор.
    client_subs = {
        device.id: (
            await subscription_service.get_current(session, device.user_id)
            if device.user_id and subs.get(device.id) is None
            else None
        )
        for device in devices
    }

    if in_python:
        devices = [
            device
            for device in devices
            if _matches_link(device, link, now=now)
            and _matches_sub(device, sub, subs, client_subs, now=now)
        ]
        if sort in PYTHON_SORTS:
            # Два прохода, а не один кортеж с reverse: перевернув кортеж целиком,
            # мы подняли бы наверх как раз пустые — роутеры без клиента и без
            # подписки. Сортировка в Python устойчива, поэтому второй проход
            # только опускает пустые вниз, не трогая порядок остальных.
            keys = {device.id: _sort_key(device, sort, subs, now=now) for device in devices}
            devices.sort(key=lambda device: keys[device.id][1], reverse=descending)
            devices.sort(key=lambda device: keys[device.id][0])
        total = len(devices)
        devices = devices[(page - 1) * size : page * size]

    # Версия, которая раздаётся сейчас: с ней сравнивается номер сборки
    # на роутере. Один запрос на страницу — иначе «отстаёт» пришлось бы
    # считать глазами, а именно этот вопрос и задают после выката.
    served = await firmware.current_release(session)
    served_build = served.version if served else 0

    items = []
    for device in devices:
        online = device.frp_online or device.is_online(
            threshold_min=settings.subscription.heartbeat_offline_min, now=now
        )
        seen = (device.last_heartbeat_at, device.last_poll_at, device.frp_last_seen_at)
        # В строке — своя подписка роутера. Подписка клиента нужна отбору
        # «своей нет, а у клиента есть» и объяснению под словом «нет».
        subscription = subs.get(device.id)
        client_subscription = client_subs.get(device.id)
        items.append(
            {
                "id": device.id,
                "mac": device.mac,
                "model": device.model or device.board or "",
                "status": str(device.status),
                "online": online,
                # The router's own view: what is wrong at the client's.
                "issues": routers_service.router_issues(
                    device, paid_by_us=_paid_by_us(device, subscription, now=now)
                ),
                "last_seen": _iso(max((value for value in seen if value), default=None)),
                "activated_at": _iso(device.activated_at),
                "wan_ip": device.last_wan_ip or "",
                "clients": (device.clients_wifi or 0) + (device.clients_dhcp or 0),
                "cpu_pct": device.cpu_pct,
                "ram_pct": device.ram_pct,
                "rx_bytes": device.rx_bytes or 0,
                "tx_bytes": device.tx_bytes or 0,
                "uptime_sec": device.uptime_sec or 0,
                "fw_version": device.fw_version or "",
                # Номер сборки и отстаёт ли он от того, что раздаётся сейчас.
                # `fw_version` («25.12.3») на этот вопрос не отвечает: это
                # версия базы, её не с чем сравнивать.
                "fw_build": device.fw_build,
                "fw_behind": bool(
                    served_build and device.fw_build and device.fw_build < served_build
                ),
                "visitor_port": device.frp_visitor_port,
                # В списке — телеграм: по нему клиенту пишут. Имя из доставки
                # тёзок не различает и в карточке видно рядом.
                "client": device.user.telegram_name if device.user else "",
                "client_name": device.user.display_name if device.user else "",
                "client_id": device.user_id,
                # Карточку клиента админка открывает по telegram_id: у неё свои
                # пользователи, и наш внутренний номер ей ничего не говорит.
                "client_tg_id": (device.user.tg_id or 0) if device.user else 0,
                "subscription_status": str(subscription.status) if subscription else "",
                "subscription_label": _label(str(subscription.status), SUBSCRIPTION_LABELS)
                if subscription
                else "",
                "status_label": _label(str(device.status), DEVICE_LABELS),
                "subscription_until": _iso(subscription.expires_at) if subscription else None,
                "subscription_days_left": _days_left(subscription.expires_at, now=now)
                if subscription
                else None,
                # Срок учётки в панели — им строка говорит о доступе, когда
                # своей подписки нет: роутеры, проданные за наличные и включённые
                # вручную, и включённые до 27 августа 2026. Сверяется воркером.
                "panel_until": _iso(device.panel_expires_at),
                "panel_days_left": _days_left(device.panel_expires_at, now=now),
                # Своей подписки нет, а у клиента есть — на другом его роутере.
                # В строке это не пишется (одна подписка — один роутер, и чужая
                # здесь читалась как «оплачен»), но отбору нужно: так находится
                # роутер, который молча не активировался.
                "subscription_elsewhere": _elsewhere(client_subscription, device),
            }
        )

    # Счётчики сверху — про весь парк, а не про страницу: оператор смотрит
    # на них, чтобы понять состояние хозяйства, и «на связи 4 из 50 на этой
    # странице» ответа на такой вопрос не даёт.
    fleet = list(await session.scalars(select(Device)))
    online_total = sum(
        1
        for device in fleet
        if device.frp_online
        or device.is_online(threshold_min=settings.subscription.heartbeat_offline_min, now=now)
    )
    pages = max(1, (total + size - 1) // size)
    return {
        "generated_at": now.isoformat(),
        "fleet_total": len(fleet),
        "online": online_total,
        "silent": len(fleet) - online_total,
        "no_client": sum(1 for device in fleet if device.user_id is None),
        "total": total,
        "page": page,
        "pages": pages,
        "per_page": size,
        "page_sizes": list(ROUTERS_PAGE_SIZES),
        # Модели для выпадающего списка — из парка, а не списком в коде:
        # они приходят от самих роутеров и новую партию никто не впишет руками.
        "models": sorted({device.model for device in fleet if device.model}),
        "states": [{"value": value, "title": title} for value, title in DEVICE_LABELS.items()],
        # Готовые скрипты — те же, что кнопками в карточке роутера. Здесь они
        # нужны для запуска сразу на отмеченных: набор один, и расходиться
        # этим двум спискам нельзя.
        "quick_commands": [
            {"name": name, "title": title}
            for name, (title, _command) in router_shell.QUICK_COMMANDS.items()
            if name not in router_shell.ONE_ROUTER_ONLY
        ],
        # Возвращаем как поняли: неизвестную колонку из чужой ссылки страница
        # не должна показывать стрелкой у заголовка, которого не сортирует.
        "sort": sort if (sort in SORT_COLUMNS or sort in PYTHON_SORTS) else "",
        "dir": "asc" if not descending else "desc",
        "routers": items,
    }


def _paid_by_us(device, subscription, *, now) -> bool:
    """Our subscription or the panel term of this router is live."""
    if subscription is not None and subscription.status in subscription_service.LIVE_STATUSES:
        return True
    return device.panel_expires_at is not None and device.panel_expires_at > now


def _device_payload(device, *, now, subscription=None):
    seen = (device.last_heartbeat_at, device.last_poll_at, device.frp_last_seen_at)
    state = device.router_state if isinstance(device.router_state, dict) else {}
    return {
        "issues": routers_service.router_issues(
            device, paid_by_us=_paid_by_us(device, subscription, now=now)
        ),
        # What the router says about itself (build 254+); None from older
        # firmware, which does not report it.
        "trial": state.get("trial"),
        "key_only": state.get("key_only"),
        "id": device.id,
        "mac": device.mac,
        "model": device.model or device.board or "",
        "fw_version": device.fw_version or "",
        "fw_build": device.fw_build,
        "status": str(device.status),
        "status_label": _label(str(device.status), DEVICE_LABELS),
        "online": device.frp_online
        or device.is_online(threshold_min=settings.subscription.heartbeat_offline_min, now=now),
        "last_seen": _iso(max((value for value in seen if value), default=None)),
        "activated_at": _iso(device.activated_at),
        "wan_ip": device.last_wan_ip or "",
        "uptime_sec": device.uptime_sec or 0,
        "clients": (device.clients_wifi or 0) + (device.clients_dhcp or 0),
        "cpu_pct": device.cpu_pct,
        "ram_pct": device.ram_pct,
        "rx_bytes": device.rx_bytes or 0,
        "tx_bytes": device.tx_bytes or 0,
        "visitor_port": device.frp_visitor_port,
    }


@router.get("/routers/{device_id}", dependencies=[Depends(require_token)])
async def router_card(device_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Карточка роутера: показания, владелец, подписка, журнал и срок в панели."""
    device = await session.scalar(
        select(Device).where(Device.id == device_id).options(selectinload(Device.user))
    )
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    now = utcnow()
    # Своя подписка роутера. Подписка владельца берётся только чтобы объяснить
    # её отсутствие — «есть, но на другом его роутере».
    subscription = await subscription_service.get_for_device(session, device.id)
    client_subscription = (
        await subscription_service.get_current(session, device.user_id)
        if device.user_id and subscription is None
        else None
    )
    events = await routers_service.recent_events(session, device_id=device_id, limit=30)
    # Заказ, по которому роутер уехал к клиенту. Из карточки роутера в него
    # ходят чаще всего: трек-номер, адрес, что именно оплачено.
    order = await session.get(Order, device.order_id) if device.order_id else None

    # Срок ручной активации знает только панель. Предел по времени тот же, что был
    # в нашей карточке: страница не должна ждать чужой сервис.
    panel_expires_at = None
    panel_username = ""
    if settings.remnawave.is_configured:
        try:
            account = await asyncio.wait_for(activation.panel_account_of(device), timeout=3)
            panel_expires_at = activation.panel_expiry_of(account)
            # Имя берём у самой панели, а не считаем по MAC. Считанное отличается
            # от заведённого регистром: всё, что создано до перехода на заглавные,
            # осталось строчным. Поиск в панели регистр не прощает, и оператор,
            # скопировав имя отсюда, ничего не находил.
            panel_username = account.username if account is not None else ""
        except TimeoutError:
            log.warning("fleet.panel_timeout", device_id=device_id)

    return {
        "router": _device_payload(device, now=now, subscription=subscription),
        "client": {
            "id": device.user_id,
            "telegram": device.user.telegram_name if device.user else "",
            # По ним админка открывает карточку клиента и ссылку «написать»:
            # свои пользователи у неё по telegram_id, наш номер ей ничего не говорит.
            "tg_id": (device.user.tg_id or 0) if device.user else 0,
            "username": (device.user.username or "") if device.user else "",
            "name": device.user.display_name if device.user else "",
            "email": (device.user.email or "") if device.user else "",
            "phone": (device.user.phone or "") if device.user else "",
        },
        "order": {
            "id": order.id,
            "number": order.public_number,
            "status": str(order.status),
            "status_label": texts.ORDER_STATUS_TITLES.get(order.status, str(order.status)),
        }
        if order
        else {},
        # Подписка этого роутера, а не любая подписка его владельца: одна
        # подписка — один роутер. Чужая, показанная здесь как «активна»,
        # читалась как «этот роутер оплачен».
        "subscription": {
            "status": str(subscription.status) if subscription else "",
            "label": _label(str(subscription.status), SUBSCRIPTION_LABELS) if subscription else "",
            "until": _iso(subscription.expires_at) if subscription else None,
            "days_left": _days_left(subscription.expires_at, now=now) if subscription else None,
            "here": subscription is not None,
            # Отдельной строкой, а не оттенком статуса: это факт про клиента,
            # а не про этот роутер. Он и объясняет, почему подписки тут нет.
            "elsewhere": subscription is None and _elsewhere(client_subscription, device),
        },
        "panel_cached": {
            # Срок по сверке воркера: карточка показывает его в плитке
            # «Подписка», когда своей нет. Ниже — живой ответ панели.
            "until": _iso(device.panel_expires_at),
            "days_left": _days_left(device.panel_expires_at, now=now),
        },
        "panel": {
            # Заведённое имя, если учётка есть; иначе то, каким она будет
            # заведена — этот случай оператору тоже надо видеть заранее.
            "username": panel_username or activation.manual_username_for(device.mac),
            "exists": bool(panel_username),
            "until": _iso(panel_expires_at),
            "active": bool(panel_expires_at and panel_expires_at > now),
        },
        # Журнал в карточке — только последние строки. Полный лежит своей
        # страницей: за месяц у роутера их набегают сотни, и карточка
        # превращалась в ленту, где ничего не найти.
        "events": [
            {"at": _iso(event.created_at), "level": event.level, "message": event.message}
            for event in events[:CARD_EVENTS]
        ],
        "quick_commands": [
            {"name": name, "title": title}
            for name, (title, _command) in router_shell.QUICK_COMMANDS.items()
        ],
    }


async def _device_or_404(session: AsyncSession, device_id: int) -> Device:
    device = await session.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return device


def _days(payload: dict) -> int:
    try:
        return max(min(int(payload.get("days", 30)), 3650), 1)
    except (TypeError, ValueError):
        return 30


@router.post("/routers/{device_id}/poll", dependencies=[Depends(require_token)])
async def poll_router(device_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Снять показания прямо сейчас. Туннель к роутеру есть только у нас."""
    device = await _device_or_404(session, device_id)
    if not device.frp_visitor_port:
        await routers_service.ensure_frp_binding(session, device)

    try:
        payload = await RouterApi(device.frp_visitor_port or 0).stats()
    except Exception as exc:  # noqa: BLE001 — причину показываем оператору как есть
        log.warning("fleet.poll_failed", device_id=device_id, error=describe(exc))
        return {"ok": False, "error": "Роутер не ответил: " + str(exc)[:160]}

    stats = routers_service.parse_stats(payload)
    routers_service.apply_stats(device, stats)
    routers_service.record_metrics(session, device, stats)
    return {"ok": True, "router": _device_payload(device, now=utcnow())}


@router.post("/routers/{device_id}/activate", dependencies=[Depends(require_token)])
async def activate_router(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Ручная активация: учётка в панели по MAC и доставка ссылки роутеру."""
    device = await _device_or_404(session, device_id)
    try:
        until = await activation.activate_manually(session, device=device, days=_days(payload))
    except activation.ActivationError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "until": until.isoformat()}


@router.post("/routers/{device_id}/secure", dependencies=[Depends(require_token)])
async def secure_router_ssh(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Moves the router to key-only SSH (see router_shell.move_to_key)."""
    device = await _device_or_404(session, device_id)
    try:
        message = await router_shell.move_to_key(device)
    except router_shell.ShellError as exc:
        return {"ok": False, "error": str(exc)}
    routers_service.add_event(
        session, device_id=device.id, mac=device.mac, level="success", message=message
    )
    return {"ok": True, "message": message}


@router.post("/routers/{device_id}/resend", dependencies=[Depends(require_token)])
async def resend_router_link(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """The router's own subscription link once more (wrong or missing link)."""
    device = await _device_or_404(session, device_id)
    try:
        username = await activation.resend_subscription(session, device=device)
    except activation.ActivationError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "username": username}


@router.post("/routers/{device_id}/extend", dependencies=[Depends(require_token)])
async def extend_router(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    device = await _device_or_404(session, device_id)
    try:
        until = await activation.extend_manually(session, device=device, days=_days(payload))
    except activation.ActivationError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "until": until.isoformat()}


@router.post("/routers/{device_id}/bind", dependencies=[Depends(require_token)])
async def bind_router(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Привязка клиента по почте, телефону, @username или id."""
    device = await _device_or_404(session, device_id)
    query = str(payload.get("client", "")).strip()
    user = await routers_service.find_user(session, query) if query else None
    if user is None:
        return {"ok": False, "error": "Клиент не найден: " + query[:60]}

    device.user_id = user.id
    if device.status in (DeviceStatus.NEW, DeviceStatus.REVOKED):
        # REVOKED тоже: иначе заново привязанный роутер остаётся отвязанным
        # и кабинет клиента его прячет.
        device.status = DeviceStatus.ASSIGNED
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Привязан клиент " + user.display_name,
    )
    return {"ok": True, "client": user.display_name}


@router.post("/routers/{device_id}/unbind", dependencies=[Depends(require_token)])
async def unbind_router(device_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    device = await _device_or_404(session, device_id)
    await _unbind(session, device)
    return {"ok": True}


@router.post("/routers/{device_id}/reset", dependencies=[Depends(require_token)])
async def reset_router(device_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Возвращает роутер на склад: как будто его только завели.

    «Отвязать клиента» для этого мало: он снимает владельца, но оставляет
    отметку об активации и привязку к заказу, а автоактивация начинается
    с проверки «уже активирован — не трогать». Повторно пройти путь
    «заказ → отгрузка → роутер вышел на связь → подписка» после отвязки
    было нельзя, и проверить его целиком — тоже.

    Подписка, лежавшая на этом роутере, возвращается в ожидание активации:
    клиент за неё заплатил, и сжигать её вместе со сбросом железа нельзя.
    Срок пойдёт заново с того момента, когда роутер снова выйдет на связь.
    """
    device = await _device_or_404(session, device_id)

    outcome = await subscription_service.release_device(session, device.id)
    returned = outcome == "pending"

    was_order = device.order_id
    # Отзыв спрашивается раз на роутер. После сброса у роутера будет новый
    # владелец — или тот же путь проверки заново, — и вопрос должен прийти.
    await session.execute(delete(RouterReview).where(RouterReview.device_id == device.id))
    device.user_id = None
    device.order_id = None
    device.activated_at = None
    device.status = DeviceStatus.NEW

    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="warning",
        message="Сброшен на склад"
        + (f", заказ {was_order} отвязан" if was_order else "")
        + RELEASE_NOTES.get(outcome, ""),
    )
    log.info("fleet.device_reset", device_id=device.id, mac=device.mac, subscription=returned)
    # Учётку в панели не трогаем: удаления у клиента панели нет, а гасить её
    # молча — значит оставить оператора гадать, почему роутер не работает.
    # Она видна в карточке и убирается там же.
    return {"ok": True, "subscription_returned": returned}


RELEASE_NOTES = {
    "pending": ", подписка возвращена в ожидание активации",
    "cancelled": ", ручная подписка отменена",
}
"""Что стало с подпиской роутера. Один набор на отвязку и сброс: разойдись
тексты, одно и то же действие читалось бы в журнале по-разному."""


async def _unbind(session: AsyncSession, device: Device) -> None:
    """Снимает клиента с роутера — вместе с подпиской, которая на нём лежала.

    Без этого подписка оставалась привязанной к роутеру без владельца: парк
    показывал у него «активна», а настоящий роутер того же клиента — «нет».
    Одна подписка — один роутер, и роутер этот должен быть чьим-то.
    """
    outcome = await subscription_service.release_device(session, device.id)
    device.user_id = None
    device.status = DeviceStatus.NEW if device.activated_at is None else DeviceStatus.REVOKED
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="warning",
        message="Клиент отвязан" + RELEASE_NOTES.get(outcome, ""),
    )


BULK_LIMITS = {
    # Записи в базе — мгновенные, тут предел только про здравый смысл.
    "status": 200,
    "unbind": 200,
    # Поход к роутеру по туннелю: пятнадцать секунд на молчащий. Идут
    # одновременно, поэтому сорок штук укладываются примерно в минуту.
    "poll": 40,
    "reboot": 40,
    # Активация — это учётка в панели, ссылка по SSH и запись срока, до минуты
    # на роутер, и всё это последовательно: параллелить многошаговую работу
    # с одной сессией базы нельзя.
    "activate": 5,
    # Своя команда: тот же путь, что у консоли в карточке, только на многих.
    "command": 40,
    # Готовый скрипт — та же команда, но из закрытого набора: опечататься
    # в том, что уходит на роутер клиента, здесь нечем.
    "quick": 40,
}
"""Свой предел на действие, а не общий.

Общий в двести упирался в таймаут админки: перезагрузка десяти молчащих
роутеров занимает больше, чем она готова ждать. Оператор видел «приложение
не ответило», роутеры при этом перезагружались, и второй щелчок перезагружал
их снова."""

BULK_CONCURRENCY = 8
"""Сколько роутеров опрашиваем одновременно. Это ожидание сети, а не работа,
и последовательный обход сорока молчащих — десять минут вместо минуты.
Предел нужен, чтобы не открыть сорок SSH-сессий разом через один туннель."""

REBOOT_COMMAND = router_shell.QUICK_COMMANDS["reboot"][1]
"""Перезагрузка идёт по SSH через туннель — другого пути к роутеру у нас нет.

Текст берём из общего списка команд: та же перезагрузка есть у клиента
в приложении, и две копии строки однажды разъедутся."""


async def _over_the_tunnel(
    session: AsyncSession, devices: list[Device], work
) -> list[tuple[Device, str]]:
    """Гоняет `work(device)` по роутерам одновременно и возвращает отказы.

    Одновременно, потому что это ожидание сети: молчащий роутер держит
    пятнадцать секунд, и сорок таких подряд — десять минут, за которые
    админка успевает бросить запрос.

    Туннели поднимаем до, а записи в журнал делаем после — всё это работа
    с сессией базы, а её нельзя трогать из нескольких задач сразу.
    """
    for device in devices:
        if not device.frp_visitor_port:
            await routers_service.ensure_frp_binding(session, device)
    await session.flush()

    guard = asyncio.Semaphore(BULK_CONCURRENCY)

    async def one(device: Device):
        async with guard:
            try:
                return device, "", await work(device)
            except Exception as exc:  # noqa: BLE001 — причину показываем как есть
                log.warning("fleet.bulk_device_failed", device_id=device.id, error=describe(exc))
                return device, str(exc)[:120] or "не ответил", None

    return list(await asyncio.gather(*(one(device) for device in devices)))


@router.post("/routers/bulk", dependencies=[Depends(require_token)])
async def bulk_routers(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Одно действие над несколькими роутерами: опрос, состояние, отвязка.

    Каждый роутер обрабатывается отдельно, и отказ одного не отменяет
    остальных: половина парка молчит всегда, и оператор, отметивший тридцать
    строк, должен получить двадцать восемь сделанных и список из двух, а не
    ошибку на всё разом.
    """
    action = str(payload.get("action", "")).strip()
    raw_ids = payload.get("ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        return {"ok": False, "error": "Не выбрано ни одного роутера."}

    target: DeviceStatus | None = None
    if action == "status":
        try:
            target = DeviceStatus(str(payload.get("status", "")).strip())
        except ValueError:
            return {"ok": False, "error": "Неизвестное состояние."}
    elif action not in BULK_LIMITS:
        return {"ok": False, "error": "Неизвестное действие."}

    limit = BULK_LIMITS[action]
    if len(raw_ids) > limit:
        return {
            "ok": False,
            "error": (
                f"За раз так можно обработать не больше {limit} роутеров — "
                "иначе страница отвалится по времени раньше, чем работа кончится."
            ),
        }

    ids = [int(value) for value in raw_ids if str(value).strip().isdigit()]
    devices = list(await session.scalars(select(Device).where(Device.id.in_(ids))))

    days = _days(payload)
    done, failed = 0, []
    outputs: list[dict] = []

    command = str(payload.get("command", "")).strip()
    if action == "command":
        if not command:
            return {"ok": False, "error": "Пустая команда."}
        if any(bad in command.lower() for bad in FORBIDDEN_COMMANDS):
            log.warning("fleet.bulk_forbidden", command=command[:120], asked=len(raw_ids))
            return {"ok": False, "error": "Эта команда запрещена из веб-консоли."}

    # Готовый скрипт называется именем из набора, а не текстом: так на роутеры
    # уходит ровно то, что написано в коде, и проверять его на запрещённое
    # не нужно — набор закрытый.
    quick_name = str(payload.get("quick", "")).strip()
    quick_title = ""
    if action == "quick":
        entry = router_shell.QUICK_COMMANDS.get(quick_name)
        if entry is None:
            return {"ok": False, "error": "Неизвестный скрипт."}
        if quick_name in router_shell.ONE_ROUTER_ONLY:
            return {"ok": False, "error": "Эта команда только для одного роутера, из его карточки."}
        quick_title, command = entry

    if action in {"poll", "reboot", "command", "quick"}:
        if action == "reboot":

            async def work(device: Device):
                return await router_shell.run(device, REBOOT_COMMAND)
        elif action in {"command", "quick"}:

            async def work(device: Device):
                return await router_shell.run(device, command)
        else:

            async def work(device: Device):
                return await RouterApi(device.frp_visitor_port or 0).stats()

        for device, error, result in await _over_the_tunnel(session, devices, work):
            if error:
                failed.append(f"{device.mac}: {error}")
                continue
            # Записи в базу — после обхода и по одной: сессия одна на запрос.
            if action == "poll":
                stats = routers_service.parse_stats(result)
                routers_service.apply_stats(device, stats)
                routers_service.record_metrics(session, device, stats)
            elif action in {"command", "quick"}:
                # Вывод показываем целиком: ради него команду и запускали.
                outputs.append(
                    {"mac": device.mac, "ok": result.ok, "output": result.output[:4000]}
                )
                # В журнале устройства — название скрипта, а не его текст:
                # через полгода «Туннель: перезапустить» скажет больше, чем
                # строка с путями к init-скриптам.
                routers_service.add_event(
                    session,
                    device_id=device.id,
                    mac=device.mac,
                    level="info",
                    message=(
                        f"Скрипт из админки: {quick_title}"
                        if action == "quick"
                        else "Команда из админки: " + command[:120]
                    ),
                )
            else:
                routers_service.add_event(
                    session,
                    device_id=device.id,
                    mac=device.mac,
                    level="warning",
                    message="Перезагрузка из админки",
                )
            done += 1
    else:
        for device in devices:
            try:
                if action == "status":
                    if device.status is not target:
                        was = str(device.status)
                        device.status = target
                        routers_service.add_event(
                            session,
                            device_id=device.id,
                            mac=device.mac,
                            level="warning" if target is DeviceStatus.BLOCKED else "info",
                            message=f"Состояние: {was} → {target}",
                        )
                elif action == "unbind":
                    await _unbind(session, device)
                elif action == "activate":
                    await activation.activate_manually(session, device=device, days=days)
            except activation.ActivationError as exc:
                failed.append(f"{device.mac}: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 — причину показываем как есть
                log.warning("fleet.bulk_failed", device_id=device.id, action=action, error=describe(exc))
                failed.append(f"{device.mac}: {str(exc)[:120]}")
                continue
            done += 1

    missing = len(ids) - len(devices)
    log.info("fleet.bulk", action=action, asked=len(ids), done=done, failed=len(failed))
    return {
        "ok": True,
        "done": done,
        "failed": failed,
        "missing": missing,
        "outputs": outputs,
    }


# --- Роутеры клиента ---------------------------------------------------------
#
# Та же привязка, что в карточке роутера и в заказе, но со стороны человека:
# оператор открывает клиента и видит, какое железо за ним числится. Ключ —
# `tg_id`: у бота свои пользователи, у нас свои, общее между ними только он.


CLIENTS_LIMIT = 200
"""Столько клиентов уходит в выпадающий список привязки. Дальше выбирать
глазами всё равно нельзя — там понадобится поиск, а не длинный список."""


@router.get("/clients", dependencies=[Depends(require_token)])
async def clients_list(session: AsyncSession = Depends(get_session)) -> dict:
    """Клиенты для выбора при привязке роутера.

    Раньше оператор вводил почту, телефон или id строкой и узнавал об опечатке
    только по отказу. Список из базы такой возможности не оставляет.
    """
    users = list(
        await session.scalars(select(User).order_by(User.id.desc()).limit(CLIENTS_LIMIT))
    )
    return {
        "total": len(users),
        "limit": CLIENTS_LIMIT,
        "clients": [
            {
                # Привязка ищет клиента по этому значению: tg_id понятнее
                # внутреннего номера и совпадает с тем, что видно в их админке.
                "value": str(user.tg_id or user.id),
                "tg_id": user.tg_id,
                "name": user.display_name,
                "username": user.username or "",
                "phone": user.phone or "",
            }
            for user in users
        ],
    }


@router.get("/clients/routers", dependencies=[Depends(require_token)])
async def routers_of_clients(tg_ids: str = "", session: AsyncSession = Depends(get_session)) -> dict:
    """MAC-адреса по списку клиентов — колонка «Роутер» в их списке клиентов.

    Одним запросом на страницу, а не по клиенту на строку: иначе список
    из тридцати человек стоил бы тридцати обращений по сети.
    """
    wanted = [int(part) for part in tg_ids.split(",") if part.strip().lstrip("-").isdigit()]
    if not wanted:
        return {"routers": {}}

    rows = await session.execute(
        select(User.id, User.tg_id, Device.id, Device.mac)
        .join(Device, Device.user_id == User.id)
        .where(User.tg_id.in_(wanted))
        .order_by(Device.id.desc())
    )
    found: dict[str, list[dict]] = {}
    owners: dict[str, int] = {}
    for user_id, tg_id, device_id, mac in rows:
        found.setdefault(str(tg_id), []).append({"id": device_id, "mac": mac})
        owners[str(tg_id)] = user_id

    # Подписка идёт той же картой: в их списке колонка «Подписка» читает их
    # таблицу, где у клиента роутера ничего нет и быть не может.
    subscriptions: dict[str, dict] = {}
    for tg_id, user_id in owners.items():
        current = await subscription_service.get_current(session, user_id)
        if current is not None:
            subscriptions[tg_id] = {
                "status": str(current.status),
                "label": _label(str(current.status), SUBSCRIPTION_LABELS),
                "until": _iso(current.expires_at),
            }

    return {
        "routers": found,
        "subscriptions": subscriptions,
        "traffic": await _panel_traffic(
            {tg_id: [item["mac"] for item in items] for tg_id, items in found.items()}
        ),
    }


async def _panel_traffic(macs_by_client: dict[str, list[str]]) -> dict[str, dict]:
    """Расход и последний выход в сеть по учёткам панели.

    Одним запросом на всю страницу: список учёток панель отдаёт целиком,
    и спрашивать её по клиенту на строку значило бы тридцать запросов
    на один список.

    Учётка ищется тремя способами, потому что заводится она двумя путями:
    клиентская активация даёт `tg{id}_{mac}` и проставляет telegram_id, ручная
    из карточки — имя из MAC и без него. Искать только по первому значит
    не находить всё, что активировано руками, а это половина парка.

    Служба аналитики бота, которая наполняла его собственные колонки трафика,
    на сервере не установлена вовсе — цифры берутся отсюда.
    """
    if not macs_by_client or not settings.remnawave.is_configured:
        return {}
    try:
        accounts = await asyncio.wait_for(remnawave.client().users(), timeout=5)
    except (TimeoutError, remnawave.RemnawaveError) as exc:
        log.warning("fleet.panel_traffic_failed", error=describe(exc))
        return {}

    # Ключи в нижнем регистре, и сверяем с ними тоже приведённое имя: имена
    # учёток стали заглавными, а заведённые раньше остались строчными.
    # Точное сравнение перестало бы узнавать половину парка, и трафик у этих
    # клиентов молча показывался бы нулевым.
    by_manual_name = {
        activation.manual_username_for(mac).lower(): tg_id
        for tg_id, macs in macs_by_client.items()
        for mac in macs
    }

    found: dict[str, dict] = {}
    for account in accounts:
        owner = str(account.telegram_id or "")
        if owner not in macs_by_client:
            owner = ""
        if not owner and account.username.startswith("tg"):
            candidate = account.username[2:].split("_", 1)[0]
            owner = candidate if candidate in macs_by_client else ""
        if not owner:
            owner = by_manual_name.get(account.username.strip().lower(), "")
        if not owner:
            continue

        current = found.setdefault(owner, {"used_bytes": 0, "online_at": ""})
        current["used_bytes"] += account.used_traffic_bytes
        if account.online_at > current["online_at"]:
            current["online_at"] = account.online_at
    return found


def _client_router_row(device: Device, *, now) -> dict:
    """Показания те же, что в карточке роутера: оператору, который открыл
    клиента по жалобе, они и нужны — а не только MAC."""
    seen = (device.last_heartbeat_at, device.last_poll_at, device.frp_last_seen_at)
    return {
        "id": device.id,
        "mac": device.mac,
        "model": device.model or device.board or "",
        "fw_version": device.fw_version or "",
        "status": str(device.status),
        "online": device.frp_online
        or device.is_online(threshold_min=settings.subscription.heartbeat_offline_min, now=now),
        "last_seen": _iso(max((value for value in seen if value), default=None)),
        "activated_at": _iso(device.activated_at),
        "clients": (device.clients_wifi or 0) + (device.clients_dhcp or 0),
        "uptime_sec": device.uptime_sec or 0,
        "rx_bytes": device.rx_bytes or 0,
        "tx_bytes": device.tx_bytes or 0,
        "wan_ip": device.last_wan_ip or "",
    }


@router.get("/clients/{tg_id}/keys", dependencies=[Depends(require_token)])
async def client_keys(tg_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Ссылки подписки роутеров клиента — то, что у телефонного клиента
    зовётся ключами.

    Вкладка «Ключи» в их админке просила их у службы xuiweb, которой на
    сервере нет, и падала пятисоткой на каждом клиенте. У роутерного клиента
    ключ — это ссылка подписки его учётки в панели: по ней оператор
    перепрошивает роутер вручную или проверяет, ту ли учётку тот получил.
    Хост в ссылке — публичный, как и у роутера: адрес панели наружу не идёт.
    """
    now = utcnow()
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        return {"has_client": False, "keys": []}
    devices = list(
        await session.scalars(
            select(Device).where(Device.user_id == user.id).order_by(Device.id.desc())
        )
    )
    keys = []
    for device in devices:
        account = None
        if settings.remnawave.is_configured:
            try:
                account = await asyncio.wait_for(activation.panel_account_of(device), timeout=3)
            except TimeoutError:
                log.warning("fleet.panel_timeout", tg_id=tg_id, mac=device.mac)
        until = activation.panel_expiry_of(account) if account else None
        url = account.subscription_url if account else ""
        keys.append(
            {
                "mac": device.mac,
                "model": texts.router_model_title(device.board or device.model),
                "username": account.username if account else "",
                "subscription_url": activation.public_subscription_url(url) if url else "",
                "until": _iso(until),
                "active": bool(until and until > now),
            }
        )
    return {"has_client": True, "keys": keys}


@router.get("/clients/{tg_id}/routers", dependencies=[Depends(require_token)])
async def client_routers(tg_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    """Роутеры клиента и список свободных — из него оператор выбирает при привязке."""
    now = utcnow()
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    devices = (
        list(
            await session.scalars(
                select(Device).where(Device.user_id == user.id).order_by(Device.id.desc())
            )
        )
        if user is not None
        else []
    )
    free = list(
        await session.scalars(
            select(Device)
            .where(Device.user_id.is_(None))
            .order_by(Device.id.desc())
            .limit(FREE_DEVICES_LIMIT)
        )
    )
    current = await subscription_service.get_current(session, user.id) if user is not None else None

    # Расход по счётчику панели: он показывает, сколько ушло через подписку,
    # а счётчики роутера считают и домашний трафик тоже. Ждать панель долго
    # нельзя — карточка клиента не должна открываться по пять секунд.
    panel_used = None
    if devices and settings.remnawave.is_configured:
        try:
            account = await asyncio.wait_for(activation.panel_account_of(devices[0]), timeout=3)
            panel_used = account.used_traffic_bytes if account else None
        except TimeoutError:
            log.warning("fleet.panel_timeout", tg_id=tg_id)

    rows = []
    for device in devices:
        row = _client_router_row(device, now=now)
        # Своя подписка у каждого роутера: одна подписка — один роутер. Общая
        # «подписка клиента» у владельца двух роутеров говорила «активна»
        # про оба, хотя доступ был только на одном.
        own = await subscription_service.get_for_device(session, device.id)
        row["subscription"] = {
            "status": str(own.status) if own else "",
            "label": _label(str(own.status), SUBSCRIPTION_LABELS) if own else "",
            "until": _iso(own.expires_at) if own else None,
            "days_left": _days_left(own.expires_at, now=now) if own else None,
        }
        rows.append(row)

    # Заказы клиента — чтобы из его карточки было видно всё: что купил, что
    # едет, что ждёт оплаты. Последние десять: старше нужны редко, а все они
    # есть в «Заказах» поиском по номеру или телефону.
    orders = (
        list(
            await session.scalars(
                select(Order)
                .where(Order.user_id == user.id)
                .order_by(Order.id.desc())
                .limit(CLIENT_ORDERS_LIMIT)
            )
        )
        if user is not None
        else []
    )

    return {
        "has_client": user is not None,
        "client": {
            "tg_id": user.tg_id or 0,
            "username": user.username or "",
            "telegram": user.telegram_name,
            "name": user.display_name,
            "phone": user.phone or "",
        }
        if user is not None
        else {},
        "routers": rows,
        "orders": [
            {
                "id": order.id,
                "number": order.public_number,
                "status": str(order.status),
                "status_label": texts.ORDER_STATUS_TITLES.get(order.status, str(order.status)),
                "total": f"{order.total or 0:.2f}",
                "paid": order.paid_at is not None,
                "created_at": _iso(order.created_at),
            }
            for order in orders
        ],
        "free": [{"mac": device.mac, "model": device.model or device.board or ""} for device in free],
        "subscription": {
            "status": str(current.status) if current else "",
            "label": _label(str(current.status), SUBSCRIPTION_LABELS) if current else "",
            "until": _iso(current.expires_at) if current else None,
        },
        "panel_used_bytes": panel_used,
    }


CLIENT_ORDERS_LIMIT = 10


FREE_DEVICES_LIMIT = 50
"""Подсказка для поля ввода, а не полный склад: список там и так есть."""


@router.post("/clients/{tg_id}/routers", dependencies=[Depends(require_token)])
async def bind_client_router(
    tg_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Привязка роутера к клиенту по MAC."""
    mac = normalize_mac(str(payload.get("mac", "")))
    if not mac:
        return {"ok": False, "error": "Некорректный MAC. Формат: A0:B1:C2:D3:E4:F5"}

    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None:
        # Оператор привязывает осознанно, и отказ «клиента нет у нас» ему ничего
        # не объясняет: у бота-то клиент есть. Заводим строку и продолжаем.
        user = User(tg_id=tg_id, username=str(payload.get("username", "")).strip()[:64] or None)
        session.add(user)
        await session.flush()

    device, _ = await routers_service.get_or_create_by_mac(
        session, mac, model=str(payload.get("model", "")).strip()[:64]
    )
    if device.user_id and device.user_id != user.id:
        return {"ok": False, "error": f"Роутер {mac} уже привязан к другому клиенту."}

    device.user_id = user.id
    if device.status in (DeviceStatus.NEW, DeviceStatus.REVOKED):
        device.status = DeviceStatus.ASSIGNED
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Привязан клиент " + user.display_name,
    )
    log.info("fleet.client_router_bound", tg_id=tg_id, mac=mac)
    return {"ok": True, "mac": mac}


@router.post("/clients/{tg_id}/routers/{device_id}/unbind", dependencies=[Depends(require_token)])
async def unbind_client_router(
    tg_id: int, device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    device = await _device_or_404(session, device_id)
    user = await session.scalar(select(User).where(User.tg_id == tg_id))
    if user is None or device.user_id != user.id:
        return {"ok": False, "error": "Этот роутер числится не за этим клиентом."}

    await _unbind(session, device)
    return {"ok": True}


@router.get("/settings", dependencies=[Depends(require_token)])
async def fleet_settings_read(session: AsyncSession = Depends(get_session)) -> dict:
    """Настройка автоактивации ровно одна — включена она или нет.

    Числа дней тут больше нет: активация выдаёт срок, который клиент оплатил
    при покупке, а не одинаковый для всех. Настройка существовала, хранилась
    и показывалась оператору, но в активации не читалась ни разу — то есть
    обещала не то, что происходило.
    """
    return {
        "auto_enabled": await settings_service.get_bool(session, "activation.auto_enabled"),
        # Контакт поддержки живёт в наших настройках, а правится отсюда:
        # другой страницы, которая пишет в них, у админки нет. Пустой — и
        # кнопка «написать в поддержку» в приложении, строка «остались
        # вопросы» в каталоге и ссылка в подвале сайта молчат все разом.
        "support_contact": await settings_service.get_str(session, "support.contact"),
    }


@router.post("/settings", dependencies=[Depends(require_token)])
async def fleet_settings_save(
    payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    # Каждое поле — только если прислано: контакт поддержки приезжает
    # зеркалом от бота одним полем, и «нет ключа» здесь не значит «выключить».
    if "auto_enabled" in payload:
        await settings_service.set_setting(
            session, "activation.auto_enabled", bool(payload.get("auto_enabled"))
        )
    if "support_contact" in payload:
        await settings_service.set_setting(
            session, "support.contact", str(payload.get("support_contact") or "").strip()
        )
    log.info("fleet.settings_saved", auto_enabled=bool(payload.get("auto_enabled")))
    return {"ok": True}


STOCK_PAGE_SIZE = 50


SHIPPED_DEVICE_STATUSES = (DeviceStatus.ASSIGNED, DeviceStatus.ACTIVE, DeviceStatus.REVOKED)
"""Уже не на полке: привязан к клиенту, работает у него или у него же изъят.
На складе таким делать нечего — склад отвечает на вопрос «что можно отгрузить»."""


@router.get("/devices", dependencies=[Depends(require_token)])
async def stock_list(
    q: str = "",
    page: int = 1,
    show_all: bool = Query(default=False, alias="all"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Склад устройств: те же роутеры, но до отгрузки.

    Отдельно от `/routers` не по прихоти: там показания и туннели, здесь —
    MAC, серийник, статус и заметка кладовщика, поиск и постранично, потому
    что коробок бывают сотни, а на связи из них — единицы.

    Отгруженные не показываются: роутер, уехавший к клиенту, со склада ушёл,
    и держать его в списке — значит каждый раз глазами отделять то, что можно
    положить в коробку, от того, что уже в пути. Найти его по-прежнему можно:
    поиск и `all=1` показывают всё.
    """
    page = max(page, 1)
    query = select(Device).options(selectinload(Device.user))
    counter = select(func.count()).select_from(Device)

    text = q.strip()
    if not show_all and not text:
        # При поиске отбор не применяем: ищут обычно как раз отгруженный,
        # чтобы понять, у кого он и что с ним.
        query = query.where(Device.status.notin_(SHIPPED_DEVICE_STATUSES))
        counter = counter.where(Device.status.notin_(SHIPPED_DEVICE_STATUSES))

    if text:
        mac = normalize_mac(text)
        pattern = f"%{text}%"
        parts = [
            Device.mac == mac if mac else Device.mac.ilike(pattern),
            Device.model.ilike(pattern),
            Device.serial.ilike(pattern),
        ]
        # Тот же приём, что и в парке: MAC ищут строкой из панели.
        bare = _mac_condition(text)
        if bare is not None:
            parts.append(bare)
        condition = or_(*parts)
        query = query.where(condition)
        counter = counter.where(condition)

    total = await session.scalar(counter) or 0
    devices = list(
        await session.scalars(
            query.order_by(Device.id.desc())
            .limit(STOCK_PAGE_SIZE)
            .offset((page - 1) * STOCK_PAGE_SIZE)
        )
    )
    now = utcnow()
    # Плитки — по всему складу, а не по странице: на них смотрят, чтобы
    # понять, сколько коробок можно отдать, а «на этой странице» на такой
    # вопрос не отвечает.
    counts = {
        str(state): int(number)
        for state, number in await session.execute(
            select(Device.status, func.count()).group_by(Device.status)
        )
    }
    # Без клиента, а срок в панели живой — роутер продан за наличные и стоит
    # у человека. На складе его нет, хотя клиента у него в системе тоже нет.
    cash_in_use = await session.scalar(
        select(func.count())
        .select_from(Device)
        .where(Device.user_id.is_(None), Device.panel_expires_at > now)
    ) or 0
    return {
        "total": total,
        "page": page,
        "pages": max((total + STOCK_PAGE_SIZE - 1) // STOCK_PAGE_SIZE, 1),
        "counts": counts,
        "cash_in_use": int(cash_in_use),
        "statuses": [str(status) for status in DeviceStatus],
        "devices": [
            {
                "id": device.id,
                "mac": device.mac,
                "model": device.model or device.board or "",
                "serial": device.serial or "",
                "status": str(device.status),
                "client": device.user.display_name if device.user else "",
                "client_tg_id": (device.user.tg_id or 0) if device.user else 0,
                "online": device.frp_online
                or device.is_online(threshold_min=settings.subscription.heartbeat_offline_min, now=now),
                "panel_until": _iso(device.panel_expires_at),
                "panel_days_left": _days_left(device.panel_expires_at, now=now),
                "activated_at": _iso(device.activated_at),
                "created_at": _iso(device.created_at),
                "note": device.admin_note or "",
            }
            for device in devices
        ],
    }


@router.post("/devices", dependencies=[Depends(require_token)])
async def stock_add(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Заведение устройства на складе до отгрузки."""
    mac = normalize_mac(str(payload.get("mac", "")))
    if not mac:
        return {"ok": False, "error": "Некорректный MAC. Формат: A0:B1:C2:D3:E4:F5"}
    exists = await session.scalar(select(Device).where(Device.mac == mac))
    if exists is not None:
        return {"ok": False, "error": f"MAC {mac} уже заведён."}

    device = Device(
        mac=mac,
        model=str(payload.get("model", "")).strip()[:64],
        serial=str(payload.get("serial", "")).strip()[:64] or None,
        status=DeviceStatus.NEW,
    )
    session.add(device)
    await session.flush()
    routers_service.add_event(
        session, device_id=device.id, mac=mac, level="info", message="Заведён на складе"
    )
    log.info("fleet.device_created", device_id=device.id, mac=mac)
    return {"ok": True, "id": device.id, "mac": mac}


@router.post("/routers/{device_id}/status", dependencies=[Depends(require_token)])
async def change_status(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    device = await _device_or_404(session, device_id)
    try:
        target = DeviceStatus(str(payload.get("status", "")).strip())
    except ValueError:
        return {"ok": False, "error": "Неизвестное состояние."}

    if device.status is target:
        return {"ok": True, "status": str(target)}
    was = str(device.status)
    device.status = target
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="warning" if target is DeviceStatus.BLOCKED else "info",
        message=f"Состояние: {was} → {target}",
    )
    log.info("fleet.device_status", device_id=device.id, was=was, now=str(target))
    return {"ok": True, "status": str(target)}


@router.post("/routers/{device_id}/note", dependencies=[Depends(require_token)])
async def save_note(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    device = await _device_or_404(session, device_id)
    device.admin_note = str(payload.get("note", "")).strip()[:2000] or None
    return {"ok": True}


@router.get("/miniapp/allowed", dependencies=[Depends(require_token)])
async def miniapp_allowed(tg_id: int = Query(0, ge=0)) -> dict:
    """Открыто ли приложение этому человеку. Спрашивает бот, прежде чем слать кнопку.

    Список один и живёт здесь, в `MINIAPP_ALLOWED_TG_IDS`. Держать его копию
    ещё и у бота значило бы однажды поправить в одном месте: кнопка приходила
    бы тому, кого приложение потом не пускает, — или наоборот, не приходила
    тому, кому открыто.

    Права проверяет не эта ручка: её зовёт наш же бот по общему токену. Здесь
    только ответ на вопрос, и ничего, кроме «да» или «нет», он не сообщает.

    `open_to_all` — ответ без имени: открыто ли приложение вообще всем. По нему
    бот решает, ставить ли кнопку в меню, не спрашивая про каждого входящего.
    Пока идёт обкатка и список закрыт, кнопки в меню нет вовсе: она привела бы
    любого в «приложение пока открыто не всем», а это хуже отсутствия кнопки.
    """
    return {
        "allowed": settings.miniapp.is_configured and settings.miniapp.is_allowed(tg_id),
        "configured": settings.miniapp.is_configured,
        "open_to_all": settings.miniapp.is_configured and settings.miniapp.open_to_all,
    }


@router.post("/routers/{device_id}/terminal-ticket", dependencies=[Depends(require_token)])
async def terminal_ticket_for(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Разовая ссылка на живой терминал роутера.

    Тем же путём, что и панель, и по той же причине: SSH идёт через туннель
    нашего контейнера. Отличие в том, что здесь открывается root-сессия,
    и запрет опасных команд, который стоит у разовых, тут не работает —
    подробности в `api/routes/terminal.py`.
    """
    device = await _device_or_404(session, device_id)
    if not device.frp_visitor_port:
        await routers_service.ensure_frp_binding(session, device)
    if not device.frp_visitor_port:
        return {"ok": False, "error": "Туннель к роутеру не выделен."}

    ticket = await terminal_ticket.issue(device_id=device.id, mac=device.mac)
    base = settings.api.admin_base_url.rstrip("/")
    return {"ok": True, "url": f"{base}/terminal/open?ticket={ticket}"}


@router.post("/routers/{device_id}/panel-ticket", dependencies=[Depends(require_token)])
async def panel_ticket_for(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Разовая ссылка на веб-панель роутера.

    Саму панель отдаём мы: туннель держит наш контейнер `frpc`, и проксировать
    её из их процесса физически нечем. Переносится не прокси, а вход — по этой
    ссылке оператор попадает на панель без входа в нашу админку.
    """
    device = await _device_or_404(session, device_id)
    if not device.frp_visitor_port:
        await routers_service.ensure_frp_binding(session, device)
    if not device.frp_visitor_port:
        return {"ok": False, "error": "Туннель к роутеру не выделен."}

    # A one-off token on the router lets support into its own panel without
    # the client's password. Written over SSH, so only the fleet key can.
    # Old firmware ignores it and shows its login page.
    support = secrets.token_urlsafe(24)
    expires = int(time.time()) + panel_ticket.SESSION_TTL_SEC
    try:
        await router_shell.run(
            device,
            "mkdir -p /tmp/titan && umask 077"
            f" && printf '%s %s\\n' '{support}' '{expires}' > /tmp/titan/support_token && echo ok",
        )
    except router_shell.ShellError as exc:
        log.info("fleet.support_token_failed", device_id=device.id, error=describe(exc))
        support = ""
    ticket = await panel_ticket.issue(
        device_id=device.id, port=device.frp_visitor_port, mac=device.mac, support=support
    )
    routers_service.add_event(
        session, device_id=device.id, mac=device.mac, level="info", message="Открыта веб-панель"
    )
    base = settings.api.admin_base_url.rstrip("/")
    return {"ok": True, "url": f"{base}/panel/open?ticket={ticket}"}


@router.post("/routers/{device_id}/ssh-password", dependencies=[Depends(require_token)])
async def ssh_password_for(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Пароль root на роутере — оператору, по кнопке.

    Считаем его мы: пароль выводится из MAC и соли `FRP_SSH_PASSWORD_SALT`,
    а соль есть только в нашем окружении. Их админка вывести его не может
    даже зная MAC — потому это ручка, а не поле в карточке.

    POST, а не GET, ровно по этой причине: пароль не должен оседать в истории
    браузера, в журнале прокси и в `Referer` соседних запросов.

    Показ пишется в журнал устройства. Пароль выводится из MAC, а тот написан
    на корпусе и виден в эфире — единственное, чем схема держится, это что
    её никто не проверял. Пока она не заменена на ключи, знать, кто и когда
    смотрел, — это всё, что у нас есть.
    """
    device = await _device_or_404(session, device_id)
    routers_service.add_event(
        session, device_id=device.id, mac=device.mac, level="info", message="Показан пароль root"
    )
    return {"ok": True, "password": router_shell.password_for(device)}


FORBIDDEN_COMMANDS = ("mkfs", "firstboot", "rm -rf /", "> /dev/mtd", "dd if=", "sysupgrade")
"""Перепрошивка и форматирование из веб-консоли — верный способ получить кирпич
у клиента на другом конце страны. Список тот же, что был в нашей админке."""


@router.post("/routers/{device_id}/console", dependencies=[Depends(require_token)])
async def console(
    device_id: int, payload: dict, session: AsyncSession = Depends(get_session)
) -> dict:
    """Разовая команда на роутере по SSH через туннель.

    Именно разовая, а не сессия: интерактивной консоли у нас никогда не было,
    и делать её ради переезда незачем. Читать журналы можно тем же способом —
    `logread`, `dmesg`.
    """
    device = await _device_or_404(session, device_id)
    command = str(payload.get("command", "")).strip()
    if not command:
        return {"ok": False, "error": "Пустая команда."}
    if any(bad in command.lower() for bad in FORBIDDEN_COMMANDS):
        log.warning("fleet.console_forbidden", device_id=device_id, command=command[:120])
        return {"ok": False, "error": "Эта команда запрещена из веб-консоли."}

    try:
        result = await router_shell.run(device, command)
    except router_shell.ShellError as exc:
        return {"ok": False, "error": str(exc)}

    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="info",
        message="Консоль: " + command[:120],
    )
    await session.commit()
    return {"ok": result.ok, "output": result.output[:20000], "command": command}


@router.post("/routers/{device_id}/quick/{name}", dependencies=[Depends(require_token)])
async def quick_command(
    device_id: int, name: str, session: AsyncSession = Depends(get_session)
) -> dict:
    """Готовый вопрос роутеру: аптайм, память, туннель, лог.

    Кнопкой, а не строкой в консоли: это те же полдюжины команд каждый раз,
    и набирать их руками — лишний повод опечататься в том, что уходит
    на устройство клиента.
    """
    device = await _device_or_404(session, device_id)
    try:
        result = await router_shell.run_quick(device, name)
    except router_shell.ShellError as exc:
        return {"ok": False, "error": str(exc)}

    title = router_shell.QUICK_COMMANDS[name][0]
    routers_service.add_event(
        session, device_id=device.id, mac=device.mac, level="info", message="Запрос: " + title
    )
    await session.commit()
    return {"ok": result.ok, "output": result.output[:20000], "command": title}


@router.get("/routers/{device_id}/events", dependencies=[Depends(require_token)])
async def router_events(
    device_id: int,
    page: int = Query(1, ge=1),
    level: str = Query("", max_length=16),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Полный журнал устройства своей страницей.

    В карточке остались последние строки: за месяц их набегают сотни, и
    карточка превращалась в ленту, где не найти ни привязку клиента, ни отказ
    активации — то, ради чего в журнал и заходят.
    """
    device = await _device_or_404(session, device_id)
    query = select(DeviceEvent).where(DeviceEvent.device_id == device.id)
    if level:
        query = query.where(DeviceEvent.level == level)

    total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = await session.scalars(
        query.order_by(DeviceEvent.id.desc())
        .limit(EVENTS_PAGE_SIZE)
        .offset((page - 1) * EVENTS_PAGE_SIZE)
    )
    return {
        "device": {"id": device.id, "mac": device.mac, "model": device.model or ""},
        "events": [
            {
                "at": _iso(row.created_at),
                "level": row.level,
                "message": row.message,
                "payload": row.payload or {},
            }
            for row in rows
        ],
        "levels": sorted(
            set(
                await session.scalars(
                    select(DeviceEvent.level).where(DeviceEvent.device_id == device.id).distinct()
                )
            )
        ),
        "total": total,
        "page": page,
        "pages": max(1, (total + EVENTS_PAGE_SIZE - 1) // EVENTS_PAGE_SIZE),
        "retention_days": EVENTS_RETENTION_DAYS,
    }


@router.post("/routers/{device_id}/events/clear", dependencies=[Depends(require_token)])
async def clear_router_events(
    device_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Чистит журнал устройства целиком — по кнопке оператора."""
    device = await _device_or_404(session, device_id)
    result = await session.execute(
        delete(DeviceEvent).where(DeviceEvent.device_id == device.id)
    )
    count = result.rowcount or 0
    routers_service.add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="warning",
        message=f"Журнал очищен, удалено записей: {count}",
    )
    log.info("fleet.events_cleared", device_id=device.id, count=count)
    return {"ok": True, "count": count}


# ── Списки доменов ────────────────────────────────────────────────────────────


@router.get("/lists", dependencies=[Depends(require_token)])
async def lists_state(session: AsyncSession = Depends(get_session)) -> dict:
    """Состояние страницы списков: источники, свой список, итог прошлой сборки."""
    sources = (
        await session.scalars(select(DomainSource).order_by(DomainSource.sort_order, DomainSource.id))
    ).all()
    manual = {row.kind: row for row in (await session.scalars(select(ManualList))).all()}
    last = await session.scalar(select(DomainBuild).order_by(DomainBuild.id.desc()).limit(1))
    base = settings.api.public_base_url.rstrip("/")
    return {
        "sources": [
            {
                "id": s.id,
                "url": s.url,
                "title": s.title,
                "kind": s.kind,
                "is_enabled": s.is_enabled,
                "last_lines": s.last_lines,
                "last_error": s.last_error,
                "last_ok_at": s.last_ok_at.isoformat() if s.last_ok_at else None,
            }
            for s in sources
        ],
        "manual": {
            kind: {
                "body": row.body if row else "",
                "updated_by": row.updated_by if row else "",
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            }
            for kind, row in ((k, manual.get(k)) for k in ListKind.ALL)
        },
        "config": {
            key: ("задан" if value else "")
            if key in domain_lists.SECRET_KEYS
            else value
            for key, value in (await domain_lists.config(session)).items()
        },
        "poll_intervals": list(domain_lists.POLL_INTERVALS),
        # Каждый список отдельной записью: домены и подсети — разные файлы
        # по разным адресам, и на странице их надо видеть порознь, а не одной
        # строкой «доменов N, подсетей M».
        "files": [
            {
                "kind": kind,
                "title": title,
                "name": domain_lists.FILE_NAMES[kind],
                "url": f"{base}/lists/{domain_lists.FILE_NAMES[kind]}",
                "lines": len(domain_lists.read_list(kind).splitlines()),
                # Куда этот адрес прописывается в прошивке. Перепутать
                # `chnlist_url` с `gfwlist_url` — значит пустить банки через
                # туннель, а заблокированное напрямую.
                "setting": domain_lists.PASSWALL_SETTINGS[kind],
            }
            for kind, title in ListKind.TITLES.items()
        ],
        "last_build": (
            {
                "domains": last.domains,
                "ips": last.ips,
                "failed_sources": last.failed_sources,
                "finished_at": last.finished_at.isoformat() if last.finished_at else None,
                "error": last.error,
                "uploaded": last.uploaded,
            }
            if last
            else None
        ),
    }


@router.post("/lists/sources", dependencies=[Depends(require_token)])
async def source_add(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Добавляет источник. Адрес уникален — тот же список дважды не нужен."""
    url = str(payload.get("url") or "").strip()
    kind = str(payload.get("kind") or ListKind.PROXY_DOMAIN).strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "error": "Адрес должен начинаться с http:// или https://"}
    if kind not in ListKind.ALL:
        return {"ok": False, "error": "Неизвестный вид списка."}
    if await session.scalar(select(DomainSource.id).where(DomainSource.url == url)):
        return {"ok": False, "error": "Такой источник уже заведён."}
    session.add(
        DomainSource(url=url, title=str(payload.get("title") or "").strip()[:120], kind=kind, sort_order=500)
    )
    return {"ok": True}


@router.post("/lists/sources/{source_id}/toggle", dependencies=[Depends(require_token)])
async def source_toggle(source_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Включает или выключает источник. Выключенный остаётся в таблице."""
    source = await session.get(DomainSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Источник не найден")
    source.is_enabled = not source.is_enabled
    return {"ok": True, "is_enabled": source.is_enabled}


@router.post("/lists/sources/{source_id}/delete", dependencies=[Depends(require_token)])
async def source_delete(source_id: int, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Удаляет источник совсем — для заведённых по ошибке.

    Обычный способ убрать категорию — выключить: адрес `.lst` через месяц
    не вспомнить, а включают их сезонно.
    """
    source = await session.get(DomainSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Источник не найден")
    await session.delete(source)
    return {"ok": True}


@router.post("/lists/manual/{kind}", dependencies=[Depends(require_token)])
async def manual_save(kind: str, payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Сохраняет свой список целиком и запоминает, кто правил.

    Чистка тут не делается намеренно: оператор должен видеть в поле ровно то,
    что вставил, включая строки, которые сборка потом отбросит. Причёсывать
    ввод на сохранении — верный способ незаметно потерять его правку.
    """
    if kind not in ListKind.ALL:
        raise HTTPException(status_code=404, detail="Неизвестный вид списка")
    body = str(payload.get("body") or "")
    added, removed = await domain_lists.save_manual(
        session, kind, body, author=str(payload.get("author") or "")
    )
    values = domain_lists.CLEANERS[kind](body)
    return {"ok": True, "accepted": len(values), "added": added, "removed": removed}


@router.post("/lists/config", dependencies=[Depends(require_token)])
async def lists_config_save(payload: dict, session: AsyncSession = Depends(get_transaction)) -> dict:
    """Интервал круга и доступ к хранилищу. Пустой секрет не затирает прежний."""
    await domain_lists.save_config(session, {k: str(v) for k, v in payload.items()})
    return {"ok": True}


@router.get("/lists/manual/{kind}/history", dependencies=[Depends(require_token)])
async def manual_history(kind: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Когда список меняли, кто и насколько.

    Тело прежней версии наружу не отдаём списком — оно нужно только при
    откате, и таскать сотню килобайт ради таблицы из трёх колонок незачем.
    """
    if kind not in ListKind.ALL:
        raise HTTPException(status_code=404, detail="Неизвестный вид списка")
    return {
        "revisions": [
            {
                "id": item.id,
                "author": item.author,
                "added": item.added,
                "removed": item.removed,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in await domain_lists.revisions(session, kind)
        ]
    }


@router.post("/lists/manual/{kind}/restore/{revision_id}", dependencies=[Depends(require_token)])
async def manual_restore(
    kind: str, revision_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Возвращает список к прежней версии.

    Сам откат тоже попадает в историю — иначе «вернул и снова сломал»
    не отследить, а именно так и выглядит вечер, когда что-то пошло не так.
    """
    if kind not in ListKind.ALL:
        raise HTTPException(status_code=404, detail="Неизвестный вид списка")
    revision = await session.get(ManualListRevision, revision_id)
    if revision is None or revision.kind != kind:
        raise HTTPException(status_code=404, detail="Версия не найдена")
    await domain_lists.save_manual(
        session, kind, revision.body, author=f"откат к версии {revision.id}"
    )
    return {"ok": True}


@router.post("/lists/manual/{kind}/import", dependencies=[Depends(require_token)])
async def manual_import(kind: str, payload: dict) -> dict:
    """Тянет свой список из файла по ссылке — для переезда с GitHub.

    Ничего не сохраняет: отдаёт причёсанное содержимое, чтобы оператор увидел
    его в поле и решил, заменять целиком или дописать. Молча подменить чужим
    файлом то, что человек правил руками, нельзя.
    """
    if kind not in ListKind.ALL:
        raise HTTPException(status_code=404, detail="Неизвестный вид списка")
    body, error = await domain_lists.import_from_url(str(payload.get("url") or "").strip(), kind)
    if error:
        return {"ok": False, "error": error}
    return {"ok": True, "body": body, "lines": len(body.splitlines())}


@router.post("/lists/build", dependencies=[Depends(require_token)])
async def lists_build(session: AsyncSession = Depends(get_transaction)) -> dict:
    """Пересобирает списки сейчас, не дожидаясь круга по расписанию.

    `force=True`: кнопку жмут как раз тогда, когда хотят увидеть результат,
    а метки версий источников про это ничего не знают — с ними круг ответил бы
    «ничего не изменилось» и не собрал ничего.
    """
    try:
        record = await domain_lists.build(session, force=True)
    except Exception as exc:  # noqa: BLE001 — оператор должен увидеть причину, а не 500
        log.error("fleet.lists_build_failed", error=describe(exc))
        return {"ok": False, "error": f"Сборка не удалась: {exc}"[:255]}
    return {
        "ok": True,
        "domains": record.domains,
        "ips": record.ips,
        "failed_sources": record.failed_sources,
        "skipped": record.skipped,
    }


# ── Обновление роутеров ───────────────────────────────────────────────────────
#
# Роутеры на прошивке Titan обновляются сами: раз в сутки берут манифест
# по постоянному адресу и действуют по нему. От панели нужно ровно две вещи —
# раздавать JSON и хранить образы. Ручек к роутеру здесь нет и быть не может:
# он о себе не сообщает ничего, и сколько устройств обновилось, панель не знает.


def _firmware_release_payload(release: FirmwareRelease) -> dict:
    _base = settings.api.public_base_url.rstrip("/")
    images = {
        image.model_key: {
            "file_name": image.file_name,
            "url": f"{settings.api.public_base_url.rstrip('/')}{image.url_path}",
            "sha256": image.sha256,
            "size": image.size_bytes,
            "uploaded_at": image.uploaded_at.isoformat() if image.uploaded_at else None,
            # Номер сборки из имени файла и сходится ли он с версией выпуска.
            # Приём образа мимо этого уже не пропускает, но выпуски, заведённые
            # раньше проверки, должны быть видны — а не молча упираться в отказ
            # при публикации.
            "build": firmware.build_number(image.file_name),
            "name_mismatch": firmware.name_mismatch(image.file_name, release.version),
            # Откуда его заберёт роутер. Видно должно быть именно это, а не
            # «настроено ли хранилище»: настроено оно на выпуск целиком,
            # а доехать мог не каждый образ.
            "stored": bool(image.remote_url),
            "download_url": image.remote_url or f"{_base}{image.url_path}",
        }
        for image in release.images
    }
    return {
        "id": release.id,
        "version": release.version,
        "notes": release.notes,
        "rollout": release.rollout,
        "rollout_max": release.rollout_max,
        "is_published": release.published_at is not None,
        "published_at": release.published_at.isoformat() if release.published_at else None,
        "created_at": release.created_at.isoformat() if release.created_at else None,
        "created_by": release.created_by,
        "images": images,
        "name_mismatch": any(item["name_mismatch"] for item in images.values()),
        # Модели без образа перечисляем отдельно: их отсутствие — не поломка,
        # а штатный способ приостановить одну модель, и на странице это должно
        # читаться как решение, а не как «забыли загрузить».
        "missing": [key for key in firmware.MODEL_KEYS if key not in images],
        # Сколько образов раздаётся с нашего канала. Пока их ноль, выпуск
        # не стоит нам трафика; иначе оператор увидит, что часть парка
        # придёт за полусотней мегабайт к нам.
        "served_by_us": sum(1 for item in images.values() if not item["stored"]),
    }


async def _firmware_or_404(session: AsyncSession, release_id: int) -> FirmwareRelease:
    release = await firmware.get_release(session, release_id)
    if release is None:
        raise HTTPException(status_code=404, detail="Выпуск не найден")
    return release


@router.get("/firmware", dependencies=[Depends(require_token)])
async def firmware_state(session: AsyncSession = Depends(get_session)) -> dict:
    """Всё, из чего собирается страница «Обновление роутеров»."""
    history = await firmware.releases(session)
    current = await firmware.current_release(session)
    draft = next((item for item in history if item.published_at is None), None)

    # Сколько роутеров на какой сборке. Считается по тому, что они сами
    # назвали при опросе, — своего отчёта об обновлении у них нет и не будет.
    # Поэтому «молчит» здесь третьей величиной, а не нулём: роутер, который
    # не отвечал, не «отстаёт», про него просто ничего не известно.
    builds = list(await session.scalars(select(Device.fw_build)))
    served = current.version if current else 0
    fleet_builds = {
        "total": len(builds),
        "on_current": sum(1 for build in builds if served and build == served),
        "behind": sum(1 for build in builds if served and build and build < served),
        "ahead": sum(1 for build in builds if served and build and build > served),
        "unknown": sum(1 for build in builds if not build),
    }

    return {
        "fleet_builds": fleet_builds,
        "models": [{"key": key, "title": title} for key, title in firmware.MODELS],
        "rollout_steps": list(firmware.ROLLOUT_STEPS),
        "rollout_warning": firmware.ROLLOUT_WARNING,
        "manifest_url": firmware.manifest_url(),
        "image_suffix": firmware.IMAGE_SUFFIX,
        "max_mb": settings.app.firmware_max_bytes // (1024 * 1024),
        "next_version": await firmware.next_version(session),
        "current": _firmware_release_payload(current) if current else None,
        "draft": _firmware_release_payload(draft) if draft else None,
        "releases": [_firmware_release_payload(item) for item in history],
    }


@router.post("/firmware/releases", dependencies=[Depends(require_token)])
async def firmware_release_create(
    payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Заводит черновик выпуска. В манифест он не попадёт, пока не опубликован."""
    try:
        release = await firmware.create_release(
            session,
            version=payload.get("version"),
            notes=str(payload.get("notes") or ""),
            author=str(payload.get("author") or ""),
        )
    except firmware.FirmwareError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "release": _firmware_release_payload(release)}


@router.post("/firmware/releases/{release_id}/upload-ticket", dependencies=[Depends(require_token)])
async def firmware_upload_ticket(
    release_id: int, payload: dict, session: AsyncSession = Depends(get_session)
) -> dict:
    """Разовая ссылка, по которой браузер оператора отправит образ прямо нам.

    Билет, а не общий токен: ссылку выдаёт их процесс, и отдай он токен
    в браузер — секрет ко всем нашим ручкам уехал бы вместе со страницей.
    """
    await _firmware_or_404(session, release_id)
    try:
        url = await firmware.issue_ticket(
            release_id=release_id, model_key=str(payload.get("model") or "")
        )
    except firmware.FirmwareError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "url": url}


@router.post("/firmware/releases/{release_id}/rollout", dependencies=[Depends(require_token)])
async def firmware_set_rollout(
    release_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Меняет долю парка. Применяется сразу: манифест собирается из базы,
    пересобирать нечего."""
    release = await _firmware_or_404(session, release_id)
    rollout = await firmware.set_rollout(session, release, payload.get("rollout"))
    return {"ok": True, "rollout": rollout}


@router.post("/firmware/releases/{release_id}/publish", dependencies=[Depends(require_token)])
async def firmware_publish(
    release_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Публикует выпуск: с этой секунды он и есть манифест."""
    release = await _firmware_or_404(session, release_id)
    try:
        await firmware.publish(
            session,
            release,
            rollout=payload.get("rollout", 0),
            storage=await object_storage.current(session),
        )
    except firmware.FirmwareError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "release": _firmware_release_payload(release)}


@router.post("/firmware/releases/{release_id}/image-delete", dependencies=[Depends(require_token)])
async def firmware_image_delete(
    release_id: int, payload: dict, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Убирает модель из выпуска — штатный способ приостановить её одну."""
    release = await _firmware_or_404(session, release_id)
    removed = await firmware.detach_image(
        session,
        release,
        str(payload.get("model") or ""),
        storage=await object_storage.current(session),
    )
    if not removed:
        return {"ok": False, "error": "Образа для этой модели в выпуске нет."}
    return {"ok": True}


@router.post("/firmware/releases/{release_id}/delete", dependencies=[Depends(require_token)])
async def firmware_release_delete(
    release_id: int, session: AsyncSession = Depends(get_transaction)
) -> dict:
    """Удаляет выпуск вместе с файлами. Раздаваемый сейчас не отдаём."""
    release = await _firmware_or_404(session, release_id)
    try:
        await firmware.delete_release(
            session, release, storage=await object_storage.current(session)
        )
    except firmware.FirmwareError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}
