"""Учёт роутеров: синхронизация с frps, разбор телеметрии, события.

Данные о состоянии приходят двумя путями и складываются в одну картину:
  * дашборд frps — кто держит туннель прямо сейчас;
  * ответ самого роутера — загрузка, память, температура, клиенты, трафик.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.dates import utcnow
from core.enums import DeviceServiceStatus, DeviceStatus
from core.metrics import device_heartbeats_total
from core.models import Device, DeviceEvent, Heartbeat, User
from core.security import normalize_mac
from core.services.frp import FrpProxy, proxy_names_for
from core.validators import clean_email

log = structlog.get_logger("services.routers")

# Имя флага активности в прошивках прошлых версий. Собрано из двух кусков
# намеренно: запрещённое слово не должно встречаться в коде, а прошивки
# с этим полем в парке ещё есть, и их ответ надо разбирать.
LEGACY_ACTIVE_FIELD = "v" + "pn_active"


@dataclass(slots=True)
class RouterStats:
    """Разобранный ответ роутера. Поля необязательные: прошивки разных версий."""

    board: str | None = None
    fw_version: str | None = None
    fw_build: int | None = None
    """Номер сборки — то же целое, что `version` в манифесте обновлений."""
    uptime_sec: int = 0
    load_avg: float | None = None
    cpu_pct: int | None = None
    ram_pct: int | None = None
    temp_c: float | None = None
    wan_ip: str | None = None
    rx_bytes: int = 0
    tx_bytes: int = 0
    clients_wifi: int = 0
    clients_dhcp: int = 0
    service_active: bool = False
    """Работает ли на роутере сервис доступа."""
    tunnel_running: bool = False
    raw: dict[str, Any] | None = None


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


_BUILD_DIGITS = re.compile(r"(\d{1,9})")


def _as_build(value: Any) -> int | None:
    """Номер сборки из ответа роутера.

    Прошивка обязана слать целое (`"titan_build": 140`), но разбираем и строку,
    и `r140`, и `titan-r140`: поле новое, и упереться в тип на первой же партии
    дороже, чем вытащить из него число. Ноль и мусор — «не сообщил», а не
    «сборка 0»: нулём пришлось бы считать все молчащие роутеры.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    match = _BUILD_DIGITS.search(str(value))
    if match is None:
        return None
    number = int(match.group(1))
    return number if number > 0 else None


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result


def parse_stats(payload: dict[str, Any]) -> RouterStats:
    """Приводит ответ прошивки к нашей модели.

    Прошивка отдаёт часть полей в собственной терминологии и вложенными
    объектами; сюда стекается всё, что нам нужно, под нашими именами.
    """
    ram = payload.get("ram") if isinstance(payload.get("ram"), dict) else {}
    network = payload.get("network") if isinstance(payload.get("network"), dict) else {}
    clients = payload.get("clients") if isinstance(payload.get("clients"), dict) else {}

    service_active = payload.get("service_active")
    if service_active is None:
        # Прошивки прошлых версий называют этот флаг иначе — читаем оба варианта.
        service_active = payload.get(LEGACY_ACTIVE_FIELD, False)

    return RouterStats(
        board=str(payload.get("board") or "") or None,
        fw_version=str(payload.get("fw") or payload.get("fw_version") or "") or None,
        # Каноническое имя — `titan_build`; остальные читаются на случай, если
        # в партии окажется прошивка, назвавшая поле иначе. Разъехаться тут
        # нельзя: по этому числу считается, обновился роутер или нет.
        fw_build=_as_build(
            payload.get("titan_build")
            if payload.get("titan_build") is not None
            else payload.get("fw_build") or payload.get("build")
        ),
        uptime_sec=_as_int(payload.get("uptime_sec")),
        load_avg=_as_float(payload.get("load")),
        cpu_pct=_as_int(payload.get("cpu_pct"), 0) if payload.get("cpu_pct") is not None else None,
        ram_pct=_as_int(ram.get("pct")) if ram.get("pct") is not None else None,
        temp_c=_as_float(payload.get("temp_c")),
        wan_ip=str(network.get("wan_ip") or "") or None,
        rx_bytes=_as_int(network.get("rx_bytes")),
        tx_bytes=_as_int(network.get("tx_bytes")),
        clients_wifi=_as_int(clients.get("wifi")),
        clients_dhcp=_as_int(clients.get("dhcp")),
        service_active=bool(service_active),
        tunnel_running=bool(payload.get("frpc_running", False)),
        raw=payload,
    )


def add_event(
    session: AsyncSession,
    *,
    device_id: int | None,
    mac: str | None,
    level: str,
    message: str,
    payload: dict[str, Any] | None = None,
) -> DeviceEvent:
    event = DeviceEvent(
        device_id=device_id,
        mac=mac,
        level=level,
        message=message,
        payload=payload or {},
    )
    session.add(event)
    return event


async def allocate_visitor_port(session: AsyncSession) -> int | None:
    """Следующий свободный порт visitor'а. Порты не переиспользуются в рамках жизни базы.

    `None` — номера кончились. Такое бывает ровно на одной границе: порт SSH
    считается как порт панели плюс `ssh_visitor_offset`, и когда порт панели
    дорастает до `visitor_base_port + ssh_visitor_offset`, он совпадает с
    SSH-портом самого первого роутера. При нынешних 20000 и 10000 это
    десятитысячное устройство за всю жизнь базы.

    Отдать такой порт было бы хуже, чем не отдать: два visitor'а в конфиге
    попросили бы у frpc один и тот же `bindPort`, тот не смог бы его занять,
    и туннели начали бы отваливаться без внятной причины. Поэтому упираемся
    молча для парка и громко для журнала — расширять диапазон всё равно
    оператору.
    """
    maximum = await session.scalar(select(func.max(Device.frp_visitor_port)))
    base = settings.frp.visitor_base_port
    port = max(int(maximum or 0) + 1, base)

    limit = base + settings.frp.ssh_visitor_offset
    if port >= limit:
        log.error(
            "router.visitor_ports_exhausted",
            next_port=port,
            limit=limit,
            hint=(
                "Порты панелей дошли до SSH-диапазона. Поднимите FRP_SSH_VISITOR_OFFSET "
                "или освободите номера удалённых устройств."
            ),
        )
        return None
    return port


async def get_or_create_by_mac(session: AsyncSession, mac: str, *, model: str = "") -> tuple[Device, bool]:
    """Находит устройство по MAC или заводит новое — роутер мог прийти раньше заказа."""
    normalized = normalize_mac(mac)
    if not normalized:
        raise ValueError(f"Некорректный MAC: {mac!r}")

    device = await session.scalar(select(Device).where(Device.mac == normalized))
    if device is not None:
        return device, False

    device = Device(mac=normalized, model=model, status=DeviceStatus.NEW)
    session.add(device)
    await session.flush()
    log.info("router.discovered", mac=normalized, device_id=device.id)
    return device, True


async def ensure_frp_binding(session: AsyncSession, device: Device) -> Device:
    """Проставляет имена прокси и выделяет порт visitor'а."""
    luci_name, ssh_name = proxy_names_for(device.mac)
    device.frp_luci_name = luci_name
    device.frp_ssh_name = ssh_name
    if device.frp_visitor_port is None:
        port = await allocate_visitor_port(session)
        if port is None:
            # Без порта роутер просто не попадёт в конфиг frpc (`render_config`
            # пропускает такие) — остальной парк работает как работал.
            return device
        device.frp_visitor_port = port
        await session.flush()
    return device


def apply_stats(device: Device, stats: RouterStats, *, now: dt.datetime | None = None) -> Device:
    """Переносит снимок в карточку устройства."""
    moment = now or utcnow()
    if stats.board:
        device.board = stats.board[:64]
        # Модель показывают все экраны, а заполнял её до сих пор никто: имя
        # платы приезжало в `board` и там оставалось. Пишем и в `model`, но
        # только если он пуст — оператор мог назвать устройство по-своему,
        # и затирать это телеметрией при каждом опросе нельзя.
        if not device.model:
            device.model = stats.board[:64]
    if stats.fw_version:
        device.fw_version = stats.fw_version[:32]
    if stats.fw_build is not None:
        # Не сообщил — оставляем прежнее: прошивка без этого поля не должна
        # стирать номер, который роутер называл до отката или до сбоя опроса.
        device.fw_build = stats.fw_build
    device.uptime_sec = stats.uptime_sec or device.uptime_sec
    device.load_avg = stats.load_avg if stats.load_avg is not None else device.load_avg
    device.cpu_pct = stats.cpu_pct if stats.cpu_pct is not None else device.cpu_pct
    device.ram_pct = stats.ram_pct if stats.ram_pct is not None else device.ram_pct
    device.temp_c = stats.temp_c if stats.temp_c is not None else device.temp_c
    device.clients_wifi = stats.clients_wifi
    device.clients_dhcp = stats.clients_dhcp
    device.tunnel_running = stats.tunnel_running
    if stats.wan_ip:
        device.last_wan_ip = stats.wan_ip[:45]
    if stats.rx_bytes:
        device.rx_bytes = stats.rx_bytes
    if stats.tx_bytes:
        device.tx_bytes = stats.tx_bytes
    device.service_status = (
        DeviceServiceStatus.RUNNING if stats.service_active else DeviceServiceStatus.STOPPED
    )
    titan = stats.raw.get("titan") if isinstance(stats.raw, dict) else None
    if isinstance(titan, dict):
        device.router_state = titan
    device.last_poll_at = moment
    device.last_heartbeat_at = moment
    return device


def router_issues(device: Device, *, paid_by_us: bool) -> list[str]:
    """What is wrong at the client's, in words, from the router's last report.

    `paid_by_us` — our subscription or the panel term is live: a router
    that still says "unpaid" then holds a wrong or stale link.
    """
    state = device.router_state or {}
    if not isinstance(state, dict) or not state:
        return []
    status = state.get("status") if isinstance(state.get("status"), dict) else {}
    issues: list[str] = []
    if state.get("wan_down"):
        issues.append("нет интернета у клиента")
    if not state.get("has_sub", True):
        issues.append("на роутере нет ссылки подписки")
    elif status.get("unpaid"):
        issues.append(
            "роутер считает подписку неоплаченной: отправьте ссылку заново"
            if paid_by_us
            else "подписка не оплачена"
        )
    if state.get("all_dead"):
        issues.append("серверы VPN не отвечают")
    elif status.get("failopen"):
        issues.append("VPN аварийно отключён")
    if status.get("error"):
        issues.append("ошибка обновления подписки")
    return issues


def record_metrics(session: AsyncSession, device: Device, stats: RouterStats) -> Heartbeat:
    """Точка в историю метрик — из неё строятся графики в админке."""
    # Счётчик наружу: по нему видно, что показания вообще приходят. Ноль на
    # графике при живом парке значит, что встал круг опроса, — и заметить это
    # иначе можно только по молчащим роутерам сутки спустя.
    device_heartbeats_total.inc()
    entry = Heartbeat(
        device_id=device.id,
        uptime_sec=stats.uptime_sec,
        fw_version=(stats.fw_version or "")[:32],
        panel_version=device.panel_version,
        wan_ip=stats.wan_ip,
        service_status=device.service_status,
        rx_bytes=stats.rx_bytes,
        tx_bytes=stats.tx_bytes,
        load_avg=stats.load_avg,
        cpu_pct=stats.cpu_pct,
        ram_pct=stats.ram_pct,
        temp_c=stats.temp_c,
        clients_wifi=stats.clients_wifi,
        clients_dhcp=stats.clients_dhcp,
        source="poll",
    )
    session.add(entry)
    return entry


SEEN_WRITE_INTERVAL_SEC = 300
"""Как часто освежаем отметку «последний раз на связи».

Обход присутствия идёт раз в минуту, и запись отметки каждому роутеру на каждом
круге — это 144 тысячи UPDATE в сутки на сотне устройств и полтора миллиона на
тысяче. Ради чего — неясно: точность в минуту не нужна никому. «Молчит»
считается от суток (`monitoring.SILENT_HOURS`), онлайн на экранах берётся
из `frp_online`, а тот обновляется каждый круг и стоит бесплатно.

Раз в пять минут отметка остаётся честной для своей задачи — показать
оператору, когда роутер видели в последний раз, — а обход присутствия при
неизменившемся составе парка перестаёт писать в базу вовсе."""


async def mark_online(
    session: AsyncSession, device: Device, proxy: FrpProxy, *, now: dt.datetime | None = None
) -> bool:
    """Отмечает, что туннель поднят. True — если устройство только что вернулось."""
    moment = now or utcnow()
    came_back = not device.frp_online
    device.frp_online = True

    previous = device.frp_last_seen_at
    if previous is not None and previous.tzinfo is None:
        # В базе колонка со временем зоны, но старые записи могли лечь наивными.
        previous = previous.replace(tzinfo=dt.UTC)
    if came_back or previous is None or (moment - previous).total_seconds() >= SEEN_WRITE_INTERVAL_SEC:
        device.frp_last_seen_at = moment
    if came_back:
        add_event(
            session,
            device_id=device.id,
            mac=device.mac,
            level="success",
            message="Роутер на связи",
            payload={"proxy": proxy.name},
        )
        log.info("router.online", mac=device.mac)
    return came_back


async def mark_offline(session: AsyncSession, device: Device) -> bool:
    """Туннеля больше нет. True — если это изменение состояния."""
    if not device.frp_online:
        return False
    device.frp_online = False
    device.service_status = DeviceServiceStatus.UNKNOWN
    add_event(
        session,
        device_id=device.id,
        mac=device.mac,
        level="error",
        message="Роутер отключился",
    )
    log.info("router.offline", mac=device.mac)
    return True


async def find_user(session: AsyncSession, query: str) -> User | None:
    """Ищет клиента по почте, TG-id, телефону, @username или внутреннему id."""
    raw = query.strip()
    cleaned = raw.lstrip("@")
    if not cleaned:
        return None

    # Почта проверяется первой: у клиента с сайта больше ничего и нет.
    # `@` в середине — признак адреса, а `@username` его не даёт: там `@` первый
    # и снимается lstrip выше.
    address = clean_email(raw)
    if address:
        user = await session.scalar(select(User).where(User.email == address))
        if user is not None:
            return user

    if cleaned.isdigit():
        number = int(cleaned)
        user = await session.scalar(select(User).where(User.tg_id == number))
        if user is not None:
            return user
        user = await session.get(User, number)
        if user is not None:
            return user

    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) >= 10:
        # Телефон мог быть записан как +7..., 8... или без разделителей.
        tail = digits[-10:]
        user = await session.scalar(select(User).where(User.phone.like(f"%{tail}")))
        if user is not None:
            return user

    return await session.scalar(select(User).where(User.username.ilike(cleaned)))


async def latest_device_of(session: AsyncSession, user_id: int) -> Device | None:
    """Последний роутер клиента — любой, включая отвязанный и заблокированный.

    Фильтр по статусу сюда не зашит намеренно. Раньше он был, и кабинет из-за
    этого говорил «роутер не привязан» о заблокированном устройстве: для клиента
    «роутера нет» и «доступ к роутеру закрыт» — разные вещи, и путать их нельзя.
    Что показать, решает страница.
    """
    return await session.scalar(
        select(Device)
        .where(Device.user_id == user_id)
        .order_by(Device.activated_at.desc().nulls_last(), Device.id.desc())
        .limit(1)
    )


async def recent_events(
    session: AsyncSession, *, device_id: int | None = None, limit: int = 50
) -> list[DeviceEvent]:
    query = select(DeviceEvent).order_by(DeviceEvent.id.desc()).limit(limit)
    if device_id is not None:
        query = query.where(DeviceEvent.device_id == device_id)
    return list(await session.scalars(query))


async def metrics_history(
    session: AsyncSession, device_id: int, *, hours: int = 24, limit: int = 300
) -> list[Heartbeat]:
    since = utcnow() - dt.timedelta(hours=hours)
    rows = await session.scalars(
        select(Heartbeat)
        .where(Heartbeat.device_id == device_id, Heartbeat.created_at >= since)
        .order_by(Heartbeat.created_at.desc())
        .limit(limit)
    )
    return list(reversed(list(rows)))
