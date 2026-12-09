"""Выполнение команд на роутере по SSH через visitor-туннель.

Ключ хоста не проверяется намеренно: мы подключаемся не к «серверу с именем»,
а к локальному порту туннеля, подлинность которого уже подтверждена ключом
STCP на уровне frp. Проверять при этом отпечаток localhost бессмысленно —
он свой у каждого роутера и меняется при перепрошивке.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path

import asyncssh
import structlog

from core.config import settings
from core.errors import describe
from core.models import Device
from core.security import decrypt_secret, encrypt_secret
from core.services import firmware

log = structlog.get_logger("services.router_shell")

# Готовые команды: их же собирала прошлая панель.
LOG_SOURCES: dict[str, tuple[str, str]] = {
    "system": ("Система", "logread | tail -n {lines}"),
    "kernel": ("Ядро", "dmesg | tail -n {lines}"),
    "service": ("Сервис доступа", "logread | grep -i passwall | tail -n {lines}"),
    "tunnel": ("Туннель frpc", "logread | grep -i frpc | tail -n {lines}"),
    "bypass": ("Обход блокировок", "logread | grep -i nfqws | tail -n {lines}"),
}

DIAG_SCRIPT = (Path(__file__).with_name("router_diag.sh")).read_text(encoding="utf-8")
"""What the router knows about itself, in words: a client's call starts here.

Plain sh over SSH, so it runs on any firmware build; a part an old build
lacks just prints nothing."""

QUICK_COMMANDS: dict[str, tuple[str, str]] = {
    # Support first: the question behind almost every call is "what is
    # wrong", and the answer is one button away, not seven commands.
    "diag": ("Диагностика", DIAG_SCRIPT),
    # A lost sticker over the phone: what was printed on it.
    "label": (
        "Данные с наклейки",
        "titan-factory env 2>/dev/null"
        " | sed 's/^F_SSID=/Сеть Wi-Fi: /; s/^F_KEY=/Пароль Wi-Fi: /;"
        " s/^F_PASS=/Пароль панели: /; s/^F_PRINTED=.*//' | grep ."
        " || echo 'Наклейки нет: роутер старого выпуска'",
    ),
    # "I forgot the panel password": back to the label's, nothing else
    # changes (the reset button would also wipe the provider login).
    "panel_pass": (
        "Пароль панели как на наклейке",
        "p=$(titan-factory env 2>/dev/null | sed -n 's/^F_PASS=//p'); [ -n \"$p\" ] || p=admin;"
        " uci set atl_panel.main.user=admin; uci set atl_panel.main.pass=\"$p\"; uci commit atl_panel;"
        " rm -f /tmp/atl_panel_sid; echo \"Логин admin, пароль: $p\"",
    ),
    "devices": ("Устройства и режимы", "titan device list 2>/dev/null"),
    # Fixes run in the background: each can take minutes, and the SSH
    # session gives up after fifteen seconds.
    "sub_update": (
        "Обновить подписку",
        "( setsid /usr/bin/titan update sub force </dev/null >/dev/null 2>&1 & );"
        " echo запущено, займёт до минуты",
    ),
    "bypass_search": (
        "Найти обход заново",
        "( setsid sh -c '/usr/bin/titan search youtube; /usr/bin/titan search discord'"
        " </dev/null >/dev/null 2>&1 & ); echo запущено, займёт до 5 минут",
    ),
    "inet_restart": ("Перезапустить интернет", "ifup wan && echo ok"),
    # `sleep 2` перед перезагрузкой нужен, чтобы SSH успел закрыть сессию:
    # без задержки роутер уходит перезагружаться прямо в разговоре, вызывающий
    # получает обрыв и считает команду неудавшейся — хотя она как раз сработала.
    "reboot": ("Перезагрузить", "sleep 2 && reboot"),
    "titan_log": ("Журнал роутера", "tail -n 60 /tmp/titan/titan.log 2>/dev/null"),
    "log_tail": ("Системный лог", "logread | tail -n 60"),
    # Туннель — первое, о чём спрашивают, когда роутер «на связи», а команды
    # не доходят: связь показывает frps, а работает через frpc на роутере.
    "frp_status": (
        "Туннель: состояние",
        "/etc/init.d/frpc status 2>&1; ps | grep -c '[f]rpc'",
    ),
    "frp_restart": ("Туннель: перезапустить", "/etc/init.d/frpc restart && sleep 1 && echo ok"),
    # Обновление прошивки вне суточного круга: скрипт на роутере сам идёт
    # за манифестом и ставит образ.
    #
    # Запускаем в фоне и сразу отпускаем сессию. Синхронно нельзя: образ
    # весит 27–54 МБ, а `ssh_timeout_sec` — пятнадцать секунд, и команда
    # обрывалась бы по таймауту на середине закачки. Оператор при этом
    # видел бы отказ у обновления, которое на самом деле идёт.
    "ota_now": (
        "Обновить прошивку",
        "nohup titan_ota.sh now >/tmp/titan_ota.log 2>&1 & echo запущено",
    ),
    # Чем кончилось — отдельной кнопкой: ответ приходит минутами позже,
    # а после успешной установки роутер уходит в перезагрузку и молчит.
    "ota_log": (
        "Обновление: лог",
        "tail -n 40 /tmp/titan_ota.log 2>/dev/null; logread -e titan_ota 2>/dev/null | tail -n 40",
    ),
    # The weekly reboot wipes the system log; firmware from build 254 saves
    # it on the way down, so "it did not work yesterday" has an answer.
    "lastboot_log": (
        "Журнал до перезагрузки",
        "if [ -s /etc/titan/lastboot.log ]; then tail -n 120 /etc/titan/lastboot.log;"
        " else echo 'Сохранённого журнала нет: роутер не перезагружался на новой прошивке'; fi",
    ),
    # The test ring: our own router takes a draft before any client does.
    # The address goes in at run time (`run_quick`), from the settings.
    "ota_trial_on": (
        "Тестовый канал: включить",
        "uci set atl_panel.main.ota_url='@TRIAL_URL@' && uci commit atl_panel"
        " && echo 'Роутер в тестовом канале: получит черновик прошивки раньше клиентов'",
    ),
    "ota_trial_off": (
        "Тестовый канал: выключить",
        "uci -q delete atl_panel.main.ota_url; uci commit atl_panel;"
        " echo 'Роутер в обычном канале: получает только опубликованные выпуски'",
    ),
}
"""Готовые команды под кнопками в карточке.

Набор закрытый и в коде, а не в базе: это ровно те вопросы, которые задают
роутеру каждый раз, и вводить их руками — лишний повод опечататься в том,
что уходит на устройство клиента."""


ONE_ROUTER_ONLY = frozenset({"ota_trial_on", "ota_trial_off"})
"""Never run over a selection of the fleet: one wrong tick, and a client's
router would take untested drafts."""


class ShellError(RuntimeError):
    """Не удалось подключиться к роутеру или выполнить команду."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    command: str
    exit_status: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        parts = [self.stdout.rstrip()]
        if self.stderr.strip():
            parts.append(f"[stderr]\n{self.stderr.rstrip()}")
        return "\n".join(part for part in parts if part) or "(пустой ответ)"

    @property
    def ok(self) -> bool:
        return self.exit_status == 0


def ssh_port_for(device: Device) -> int:
    """Порт SSH-туннеля: порт панели плюс смещение из настроек."""
    if not device.frp_visitor_port:
        raise ShellError("Для роутера ещё не выделен туннель")
    return device.frp_visitor_port + settings.frp.ssh_visitor_offset


def derive_password(mac: str, salt: str) -> str:
    """Пароль root, как его считает прошивка при первом запуске.

    MAC без разделителей в нижнем регистре, к нему приписывается соль,
    от строки берётся sha256 и первые 16 символов шестнадцатеричной записи.
    """
    normalized = mac.replace(":", "").replace("-", "").lower()
    digest = hashlib.sha256(f"{normalized}{salt}".encode()).hexdigest()
    return digest[:16]


def passwords_for(device: Device) -> list[str]:
    """Пароли, которыми пробуем войти, в порядке от точного к общему.

    Их несколько, потому что парк смешанный: часть роутеров ещё со стоковым
    паролем, часть уже перепрошита и считает его из MAC. Раньше выбирался
    ровно один — заданная соль отменяла статический пароль, и стоковый роутер
    не открывался вовсе, хотя пароль от него известен и лежит в настройках.
    """
    candidates: list[str] = []

    if device.ssh_password_enc:
        try:
            candidates.append(decrypt_secret(device.ssh_password_enc, aad=f"ssh:{device.id}"))
        except Exception:  # noqa: BLE001 — ключ шифрования мог смениться
            log.warning("router_shell.device_password_unreadable", device_id=device.id)

    salt = settings.frp.ssh_password_salt.get_secret_value()
    if salt:
        candidates.append(derive_password(device.mac, salt))

    static = settings.frp.ssh_password.get_secret_value()
    if static:
        candidates.append(static)

    # Повторы убираем: одинаковый пароль дважды — это лишний отказ логина
    # в журнале роутера и лишняя секунда ожидания на каждой команде.
    return list(dict.fromkeys(password for password in candidates if password))


_KEY_CACHE: dict[str, asyncssh.SSHKey] = {}


def fleet_key() -> asyncssh.SSHKey | None:
    """The fleet's private key from FRP_SSH_KEY, or None when it is not set."""
    raw = settings.frp.ssh_key.get_secret_value().strip()
    if not raw:
        return None
    if raw not in _KEY_CACHE:
        try:
            text = base64.b64decode(raw).decode() if "BEGIN" not in raw else raw
            _KEY_CACHE[raw] = asyncssh.import_private_key(text)
        except (ValueError, asyncssh.KeyImportError) as exc:
            log.error("router_shell.key_unreadable", error=describe(exc))
            return None
    return _KEY_CACHE[raw]


def fleet_public_key() -> str:
    """The OpenSSH public line of the fleet key ("" without one)."""
    key = fleet_key()
    return key.export_public_key().decode().strip() if key is not None else ""


def password_for(device: Device) -> str:
    """Первый подходящий пароль. Для показа оператору — там нужен один."""
    candidates = passwords_for(device)
    return candidates[0] if candidates else ""


def store_password(device: Device, password: str) -> None:
    """Сохраняет индивидуальный пароль роутера в зашифрованном виде."""
    device.ssh_password_enc = encrypt_secret(password, aad=f"ssh:{device.id}") if password else None


async def connect(
    device: Device,
    *,
    timeout: float | None = None,  # noqa: ASYNC109 — предел уходит в asyncssh, а не в asyncio.timeout
):
    """Открывает SSH-соединение с роутером, перебирая известные пароли.

    Возвращает соединение — закрывать его вызывающему. Отдельной функцией,
    потому что подбор пароля нужен и разовой команде, и живому терминалу,
    а две копии этого цикла разошлись бы на первой же правке.

    Перебираем только отказ логина: на недоступном туннеле следующий пароль
    ничего не изменит, а лишние попытки удвоят ожидание там, где отвечать
    всё равно некому.
    """
    key = fleet_key()
    candidates = passwords_for(device)
    if key is None and not candidates:
        raise ShellError("Пароль SSH неизвестен: задайте FRP_SSH_PASSWORD_SALT или пароль роутера вручную")

    port = ssh_port_for(device)
    limit = timeout or settings.frp.ssh_timeout_sec

    denied: Exception | None = None
    if key is not None:
        # The key first: routers on it refuse passwords altogether.
        try:
            return await asyncssh.connect(
                settings.frp.visitor_host,
                port=port,
                username=settings.frp.ssh_user,
                client_keys=[key],
                password=None,
                agent_path=None,
                preferred_auth=("publickey",),
                known_hosts=None,
                connect_timeout=limit,
                login_timeout=limit,
            )
        except asyncssh.PermissionDenied as exc:
            denied = exc
            log.info("router_shell.key_rejected", device_id=device.id, mac=device.mac)
        except (TimeoutError, asyncssh.Error, OSError) as exc:
            raise ShellError(f"Не удалось подключиться к роутеру: {exc}") from exc
    for attempt, password in enumerate(candidates, start=1):
        try:
            return await asyncssh.connect(
                settings.frp.visitor_host,
                port=port,
                username=settings.frp.ssh_user,
                password=password,
                known_hosts=None,
                connect_timeout=limit,
                login_timeout=limit,
            )
        except asyncssh.PermissionDenied as exc:
            denied = exc
            log.info(
                "router_shell.password_rejected",
                device_id=device.id,
                mac=device.mac,
                attempt=attempt,
                of=len(candidates),
            )
        except (TimeoutError, asyncssh.Error, OSError) as exc:
            raise ShellError(f"Не удалось подключиться к роутеру: {exc}") from exc

    raise ShellError("Роутер отклонил логин или пароль SSH") from denied


async def run(
    device: Device,
    command: str,
    *,
    timeout: float | None = None,  # noqa: ASYNC109 — предел задаёт вызывающий, сессия своя на команду
    stdin: str | None = None,
) -> CommandResult:
    """Выполняет одну команду и возвращает её вывод.

    `stdin` — для значений от клиента, которые нельзя вписывать в саму
    команду: пароль Wi-Fi в командной строке попал бы и в журнал ниже,
    и в оболочку роутера как текст, который она разбирает. Со входа его
    читает `read`, и оболочка его не толкует.
    """
    limit = timeout or settings.frp.ssh_timeout_sec
    connection = await connect(device, timeout=limit)
    try:
        result = await connection.run(command, check=False, timeout=limit, input=stdin)
    except (TimeoutError, asyncssh.Error, OSError) as exc:
        raise ShellError(f"Не удалось выполнить команду: {exc}") from exc
    finally:
        connection.close()

    log.info(
        "router_shell.command",
        device_id=device.id,
        mac=device.mac,
        exit_status=result.exit_status,
        command=command[:120],
    )
    return CommandResult(
        command=command,
        exit_status=result.exit_status if result.exit_status is not None else -1,
        stdout=str(result.stdout or "")[:60000],
        stderr=str(result.stderr or "")[:8000],
    )


async def read_log(device: Device, source: str, *, lines: int = 200) -> CommandResult:
    """Забирает журнал роутера по одной из известных категорий."""
    entry = LOG_SOURCES.get(source)
    if entry is None:
        raise ShellError(f"Неизвестный журнал: {source}")
    _, template = entry
    return await run(device, template.format(lines=max(min(lines, 1000), 10)))


async def run_quick(device: Device, name: str) -> CommandResult:
    entry = QUICK_COMMANDS.get(name)
    if entry is None:
        raise ShellError(f"Неизвестная команда: {name}")
    return await run(device, entry[1].replace("@TRIAL_URL@", firmware.trial_manifest_url()))


LOCK_SCRIPT = r"""
p=$(od -An -tx1 -N12 /dev/urandom | tr -d ' \n')
[ ${#p} -ge 24 ] || { echo "no randomness"; exit 1; }
printf '%s\n%s\n' "$p" "$p" | passwd root >/dev/null 2>&1 || { echo "passwd failed"; exit 1; }
for s in $(uci -q show dropbear | sed -n 's/^\(dropbear\.[^.=]*\)=dropbear$/\1/p'); do
  uci set "$s.PasswordAuth=off"; uci set "$s.RootPasswordAuth=off"
done
uci commit dropbear
rm -f /tmp/root_pass.txt
( sleep 2; /etc/init.d/dropbear restart ) </dev/null >/dev/null 2>&1 &
echo locked
"""
"""Turns password logins off and makes the root password unknown to anyone.

Runs only after the fleet key has been checked to open the router: once it
has run, the key is the only way in (and the LuCI login is closed too)."""


async def move_to_key(device: Device) -> str:
    """Puts the fleet key on the router, checks it, then closes passwords.

    The password salt was public and the tunnel secret sits in the firmware
    repository, so anyone could reach a router and log in as root. After
    this only the holder of FRP_SSH_KEY can. Safe to repeat.
    """
    public = fleet_public_key()
    if not public:
        raise ShellError("Ключ парка не задан: добавьте FRP_SSH_KEY в .env")
    added = await run(
        device,
        "mkdir -p /etc/dropbear && touch /etc/dropbear/authorized_keys"
        " && chmod 600 /etc/dropbear/authorized_keys"
        f" && (grep -qF '{public}' /etc/dropbear/authorized_keys"
        f" || echo '{public}' >> /etc/dropbear/authorized_keys) && echo added",
    )
    if "added" not in added.stdout:
        raise ShellError(f"Ключ не записан: {added.output[:200]}")

    # The key alone must open the router before passwords go away.
    limit = settings.frp.ssh_timeout_sec
    try:
        connection = await asyncssh.connect(
            settings.frp.visitor_host,
            port=ssh_port_for(device),
            username=settings.frp.ssh_user,
            client_keys=[fleet_key()],
            password=None,
            agent_path=None,
            preferred_auth=("publickey",),
            known_hosts=None,
            connect_timeout=limit,
            login_timeout=limit,
        )
    except (TimeoutError, asyncssh.Error, OSError) as exc:
        raise ShellError(f"Вход по ключу не прошёл, пароли оставлены: {exc}") from exc
    try:
        result = await connection.run(LOCK_SCRIPT, check=False, timeout=limit)
    finally:
        connection.close()
    if "locked" not in (result.stdout or ""):
        raise ShellError(f"Пароли не закрыты: {(result.stdout or '')[:120]} {(result.stderr or '')[:120]}")
    log.info("router_shell.moved_to_key", device_id=device.id, mac=device.mac)
    return "Вход только по ключу парка: пароли закрыты, пароль root сменён на случайный."
