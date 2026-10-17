"""Новая оболочка приложения: свой адрес, переключатель и сторожа её файлов.

Новая версия лежит в `api/static/miniapp2/` рядом с прежней, а не вместо неё:
прежняя оформляет заказ и принимает оплату заказа и доставки, а новая пока
ведёт за этим в бот (продление в ней есть). Её обкатывают по прямой ссылке
`/app/v2`, а на `/app` пускают одной строкой `MINIAPP_PAGE=v2` — бот при этом
не трогается, все его кнопки ведут на `/app`.

Отсюда и главная ловушка в файлах. Страница отдаётся с двух адресов, `/app`
и `/app/v2`, а лежит в `/static/miniapp2/`. Относительная ссылка `app.css`
на `/app` превращается в `/app.css`, `../assets/` — в `/assets/`, и оба
отвечают страницей 404: приложение открывается голым текстом без стилей и
скрипта. В браузере разработчика, открывшего файл с диска, всё при этом
выглядит исправным — поэтому ловим здесь, а не глазами.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from api.routes import miniapp
from core.config import settings
from tests.test_miniapp_auth import TOKEN

MINE = 614685408

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "api" / "static"
NEXT = STATIC / "miniapp2"
PREFIX = "/static/miniapp2/"
OLD_PAGE_FILE = STATIC / "miniapp" / "index.html"
PAGE_FILE = NEXT / "index.html"
PAGE = PAGE_FILE.read_text(encoding="utf-8")
SCRIPTS = {path.name: path.read_text(encoding="utf-8") for path in sorted(NEXT.rglob("*.js"))}
STYLES = {path: path.read_text(encoding="utf-8") for path in sorted(NEXT.rglob("*.css"))}
TEXTS = sorted(path for path in NEXT.rglob("*") if path.suffix in {".html", ".js", ".css", ".svg", ".json"})


def _now(path: Path) -> str:
    """Файл как он есть сейчас: страницу правят, пока идут тесты."""
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def client() -> TestClient:
    from api.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings.miniapp, "bot_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings.miniapp, "allowed_tg_ids", [MINE])


@pytest.fixture
def switched_off(monkeypatch):
    monkeypatch.setattr(settings.miniapp, "bot_token", SecretStr(""))
    monkeypatch.setattr(settings.miniapp, "allowed_tg_ids", [])


class TestTheNewShellHasItsOwnAddress:
    """`/app/v2` — то, что тестеры открывают по прямой ссылке до переключения."""

    @pytest.mark.parametrize("path", ["/app/v2", "/app/v2/"])
    def test_page_opens_without_signature(self, client, configured, path):
        """Страница пустая: подпись появляется только в браузере Telegram."""
        response = client.get(path)
        assert response.status_code == 200
        assert response.text == _now(PAGE_FILE), "по этому адресу должна быть новая оболочка"
        assert "telegram-web-app.js" in response.text

    def test_page_is_not_cached(self, client, configured):
        """Как и прежняя: запомненная страница тянула бы старые версии файлов."""
        response = client.get("/app/v2")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("text/html")

    @pytest.mark.parametrize("path", ["/app/v2", "/app/v2/"])
    def test_page_is_hidden_while_the_app_is_off(self, client, switched_off, path):
        """Иначе обкатка шла бы мимо выключателя, которым закрыта прежняя."""
        response = client.get(path)
        assert response.status_code == 404
        # Оболочка — страница: тестеру наш экран, а не `{"error": …}`.
        assert response.headers["content-type"].startswith("text/html")

    def test_the_switch_does_not_move_this_address(self, client, configured, monkeypatch):
        """Ссылка у тестеров одна и та же, что бы ни стояло на `/app`."""
        monkeypatch.setattr(settings.miniapp, "page", "v1")
        assert client.get("/app/v2").text == _now(PAGE_FILE)


class TestWhichShellOpensAtApp:
    """`MINIAPP_PAGE` решает, что получают все кнопки бота, — и откатывается так же."""

    def test_v1_serves_the_old_shell(self, client, configured, monkeypatch):
        """Это и значение по умолчанию, и откат: одна и та же строка в `.env`."""
        monkeypatch.setattr(settings.miniapp, "page", "v1")
        response = client.get("/app")
        assert response.status_code == 200
        assert response.text == _now(OLD_PAGE_FILE)
        assert "/static/miniapp/app.js" in response.text

    @pytest.mark.parametrize("path", ["/app", "/app/"])
    def test_the_switch_serves_the_new_shell(self, client, configured, monkeypatch, path):
        monkeypatch.setattr(settings.miniapp, "page", "v2")
        response = client.get(path)
        assert response.status_code == 200
        assert response.text == _now(PAGE_FILE)
        assert response.headers["cache-control"] == "no-store"

    def test_the_switch_does_not_open_a_closed_app(self, client, switched_off, monkeypatch):
        """Переключатель выбирает страницу, а не открывает приложение."""
        monkeypatch.setattr(settings.miniapp, "page", "v2")
        assert client.get("/app").status_code == 404


# --- файлы новой оболочки ---------------------------------------------------


class _Addresses(HTMLParser):
    """Все адреса из атрибутов разметки: что страница грузит и куда ведёт."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, dict[str, str], str]] = []

    def handle_starttag(self, tag, attrs):
        named = {key: value or "" for key, value in attrs}
        for attr in ("src", "href", "poster"):
            if named.get(attr):
                self.found.append((tag, named, named[attr].strip()))
        for item in named.get("srcset", "").split(","):
            if item.strip():
                self.found.append((tag, named, item.split()[0]))


def _addresses() -> list[tuple[str, dict[str, str], str]]:
    parser = _Addresses()
    parser.feed(PAGE)
    return parser.found


def _is_local(address: str) -> bool:
    """Свой адрес. Якоря (`#home`, `#i-router`) и чужие схемы — не файлы."""
    if address.startswith("#") or address.startswith("//"):
        return False
    return not re.match(r"[a-z][a-z0-9+.-]*:", address, re.I)


LOCAL = [address for _tag, _attrs, address in _addresses() if _is_local(address)]
ROUTES = sorted({route.path for route in miniapp.router.routes})


def _route_methods() -> dict[str, set[str]]:
    """Какие методы принимает каждый путь: у `/app/api/renew` их два, у `/router/reboot` один."""
    found: dict[str, set[str]] = {}
    for route in miniapp.router.routes:
        found.setdefault(route.path, set()).update(getattr(route, "methods", None) or ())
    return found


METHODS = _route_methods()


def _code(text: str) -> str:
    """Текст без комментариев: в них упоминают что угодно, в том числе старые пути."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    return re.sub(r"(?m)(^|\s)//[^\n]*", r"\1", text)


CODE = {name: _code(text) for name, text in SCRIPTS.items()}


def _on_disk(address: str) -> Path:
    path = urlsplit(address).path
    return STATIC / path.removeprefix("/static/")


def _known_route(path: str, method: str | None = None) -> bool:
    """Есть ли такой путь у роутера приложения — и, если метод известен, с этим методом.

    Хвостовой `/` значит, что дальше в адрес подставляется переменная
    (`'/app/api/orders/' + id`), — тогда достаточно начала пути. Звёздочка —
    подстановка внутри шаблонной строки, на её месте может быть что угодно.
    """
    parts = path.strip("/").split("/")
    open_end = path.endswith("/")
    for route in ROUTES:
        segments = route.strip("/").split("/")
        if open_end:
            if len(segments) <= len(parts):
                continue
            segments = segments[: len(parts)]
        elif len(segments) != len(parts):
            continue
        if all(
            seg == part or seg.startswith("{") or "*" in part
            for seg, part in zip(segments, parts, strict=True)
        ) and (method is None or method in METHODS.get(route, set())):
            return True
    return False


# Вызов обёртки из api.js: она сама дописывает `/app/api` и выбирает метод по телу.
# API.request(path, opts) и API.ssh(deviceId, path, opts) — путь первым или вторым аргументом
CALL = re.compile(r"\b(?:TitanAPI|API)\.(request|ssh)\(")
LITERAL = r"""["'`](/[^"'`\s]*)"""
NAME = r"[A-Za-z_$][\w$]*"


def _call_args(code: str, start: int) -> list[str]:
    """Аргументы вызова от позиции сразу за «(»: делим по запятым верхнего уровня.

    Строки, в том числе шаблонные, проходим целиком — запятые и скобки в них не в счёт.
    """
    args: list[str] = []
    depth, begin, i = 0, start, start
    while i < len(code):
        char = code[i]
        if char in "\"'`":
            end = i + 1
            while end < len(code) and code[end] != char:
                end += 2 if code[end] == "\\" else 1
            i = end + 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif char == "," and depth == 0:
            args.append(code[begin:i].strip())
            begin = i + 1
        i += 1
    args.append(code[begin:i].strip())
    return [arg for arg in args if arg]


def _path_literals(code: str, at: int, expr: str) -> list[str]:
    """Пути из аргумента: литерал, обе ветки тернарника или переменная, собранная выше вызова.

    `const path = ask ? `/router?device_id=${ask}` : '/router'` — главный вызов экрана роутера
    передаёт путь именно так, и опечатка в нём видна была бы только в Telegram.
    """
    found = re.findall(LITERAL, expr)
    if not found and re.fullmatch(NAME, expr):
        defined = list(re.finditer(rf"\b(?:const|let|var)\s+{re.escape(expr)}\s*=\s*([^;\n]+)", code[:at]))
        if defined:
            found = re.findall(LITERAL, defined[-1].group(1))
    return found


def _method(opts: str) -> str | None:
    """GET без тела, POST с телом — так решает обёртка (`opts.body !== undefined`).

    Настройки переменной (`request(path, opts)`) отсюда не разобрать — тогда `None`.
    """
    if re.fullmatch(NAME, opts):
        return None
    return "POST" if re.search(r"(?:^|[{,])\s*body\s*[:,}]", opts) else "GET"


def _full(raw: str) -> str:
    path = re.sub(r"\$\{[^}]*(\}|$)", "*", raw).split("?")[0].split("#")[0]
    return path if path.startswith("/app/") else "/app/api" + path


def _calls_the_scripts_make() -> tuple[list[tuple[str, str | None, str]], list[str]]:
    """Что зовут скрипты: (файл, метод, путь целиком), и вызовы, которые разобрать не вышло.

    Метод неизвестен (`None`) у полных путей строкой вне вызова — им сверяем только путь.
    """
    found: list[tuple[str, str | None, str]] = []
    unclear: list[str] = []
    for name, code in CODE.items():
        # Полный путь строкой: '/app/api/router/reboot', `/app/api/router?device_id=${id}`.
        for raw in re.findall(r"""["'`](/app/[^"'`\s]*)""", code):
            if _full(raw) != "/app/api":  # основа адреса, к ней дописывают путь
                found.append((name, None, _full(raw)))
        for call in CALL.finditer(code):
            args = _call_args(code, call.end())
            first = 1 if call.group(1) == "ssh" else 0
            where = f"{name}: {code[call.start() : call.end() + 60].splitlines()[0]}…"
            if len(args) <= first:
                unclear.append(where)
                continue
            paths = _path_literals(code, call.start(), args[first])
            method = _method(args[first + 1]) if len(args) > first + 1 else "GET"
            if not paths or method is None:
                unclear.append(where)
                continue
            found.extend((name, method, _full(raw)) for raw in paths)
    return found, unclear


def _css_urls() -> list[tuple[str, str]]:
    """Куда ведут `url(...)` стилей — уже относительно самого файла стилей."""
    found: list[tuple[str, str]] = []
    for path, text in STYLES.items():
        name = path.relative_to(NEXT).as_posix()
        for raw in re.findall(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", _code(text)):
            if raw.startswith(("#", "data:")) or not _is_local(raw):
                continue
            found.append((name, urljoin(PREFIX + name, raw)))
    return found


class TestTheAddressesWorkFromBothPlaces:
    """Страница отдаётся с `/app` и `/app/v2`, лежит в `/static/miniapp2/`."""

    def test_there_is_something_to_check(self):
        """Сломайся разбор — проверки ниже прошли бы на пустом списке."""
        assert LOCAL, "в разметке не нашлось ни одного своего адреса"

    @pytest.mark.parametrize("address", LOCAL)
    def test_every_local_address_is_absolute(self, address):
        assert address.startswith(PREFIX) or (
            address.startswith("/app/") and _known_route(urlsplit(address).path)
        ), f"{address} — с /app и /app/v2 это разные файлы; нужен {PREFIX}… или /app/…"

    def test_no_step_up_in_the_page(self):
        assert "../" not in _code(PAGE), "../ от /app и от /app/v2 ведёт в разные места"

    @pytest.mark.parametrize("name", sorted(CODE))
    def test_no_step_up_in_the_scripts(self, name):
        """Адреса из скрипта браузер считает от страницы, а не от файла скрипта."""
        assert not re.search(r"""["'`=]\s*\.\./""", CODE[name]), name

    @pytest.mark.parametrize("name", sorted(CODE))
    def test_markup_built_by_scripts_uses_absolute_addresses(self, name):
        for address in re.findall(r"""\b(?:src|href)=\\?["']([^"'\\]+)""", CODE[name]):
            if address.startswith(("$", "#", "/")) or not _is_local(address):
                continue
            pytest.fail(f"{name}: {address} — относительный адрес, от /app он не откроется")

    def test_every_mentioned_file_exists(self):
        mentioned = [address for address in LOCAL if address.startswith(PREFIX)]
        for name, code in CODE.items():
            for raw in re.findall(r"""["'`](/static/[^"'`\s$]+)""", code):
                assert raw.startswith(PREFIX), f"{name}: {raw} — чужая папка статики"
                mentioned.append(raw)
        missing = sorted({address for address in mentioned if not _on_disk(address).is_file()})
        assert not missing, f"файлов нет на диске: {missing}"

    @pytest.mark.parametrize(("css", "address"), _css_urls())
    def test_every_style_url_exists(self, css, address):
        """`url()` в стилях считается от файла стилей — с этим всё в порядке, если файл есть."""
        assert address.startswith(PREFIX), f"{css}: {address} — вне {PREFIX}"
        assert _on_disk(address).is_file(), f"{css}: {address} — файла нет"


class TestTheVersionInTheAddresses:
    """`/static` отдаётся без `Cache-Control`, и встроенный браузер держит файлы
    по своему разумению. Номер в адресе — единственный способ сказать ему,
    что файл новый. Разъехавшиеся номера — половина приложения из кэша."""

    def test_scripts_and_styles_carry_a_version(self):
        bare = [
            address
            for address in LOCAL
            if urlsplit(address).path.endswith((".js", ".css")) and not re.search(r"[?&]v=\d+", address)
        ]
        assert not bare, f"без номера версии: {bare}"

    def test_every_version_is_the_same(self):
        versions = {int(found) for found in re.findall(r"[?&]v=(\d+)", " ".join(LOCAL))}
        assert len(versions) == 1, f"номера разъехались или их нет: {sorted(versions)}"
        assert min(versions) >= 1

    def test_preloaded_fonts_are_the_ones_the_styles_ask_for(self):
        """Предзагрузка по другому адресу (хотя бы с другим `?v=`) — это
        второе скачивание того же шрифта, а не ускорение."""
        wanted = {address for _css, address in _css_urls()}
        for tag, attrs, address in _addresses():
            if tag == "link" and attrs.get("as") == "font" and address.startswith(PREFIX):
                assert address in wanted, f"{address} не совпадает ни с одним url() в стилях"


class TestWhatThePageTalksTo:
    def test_scripts_come_only_from_us_and_telegram(self):
        """Скрипт на странице видит подпись входа клиента — чужому её не даём."""
        for tag, _attrs, address in _addresses():
            if tag == "script":
                assert address.startswith((PREFIX, "https://telegram.org/")), address

    def test_every_call_is_understood(self):
        """Путь, который здесь не разобрать, здесь и не проверить: пусть лучше упадёт сразу."""
        _found, unclear = _calls_the_scripts_make()
        assert not unclear, f"не разобрать путь или метод вызова: {unclear}"

    def test_the_main_calls_are_seen(self):
        """Сломайся разбор — проверка путей ниже прошла бы, не увидев главного.

        Экран роутера собирает путь в переменную, а перезагрузку и обновление
        выбирает тернарником: прежний разбор их пропускал.
        """
        seen = {(method, path) for _name, method, path in _calls_the_scripts_make()[0]}
        wanted = {
            ("GET", "/app/api/home"),
            ("GET", "/app/api/router"),
            ("POST", "/app/api/router/reboot"),
            ("POST", "/app/api/router/update"),
            ("GET", "/app/api/renew"),
            ("POST", "/app/api/renew"),
        }
        assert wanted <= seen, f"разбор не увидел: {sorted(wanted - seen)}"

    def test_every_called_path_exists(self):
        """Опечатка в пути или GET вместо POST видна только в Telegram — 404 или 405,
        и то как «что-то не загрузилось»."""
        unknown = [
            f"{name}: {method or ''} {path}".replace(":  ", ": ")
            for name, method, path in _calls_the_scripts_make()[0]
            if not _known_route(path, method)
        ]
        assert not unknown, f"таких путей (или методов) у приложения нет: {unknown}"

    def test_the_signature_goes_in_the_header_the_server_reads(self):
        calls_data = any("/app/api" in code or CALL.search(code) for code in CODE.values())
        if not calls_data:
            pytest.skip("скрипты пока не ходят за данными")
        header = miniapp.INIT_DATA_HEADER.lower()
        assert any(header in code.lower() for code in CODE.values()), (
            f"без заголовка {miniapp.INIT_DATA_HEADER} сервер не узнает, кто это"
        )

    @pytest.mark.parametrize("name", sorted(CODE))
    def test_the_scripts_never_send_tg_id(self, name):
        """Номер клиента сервер берёт только из подписи и присланный затирает.

        Отправлять его — значит однажды поверить ему где-то ещё. Читать из
        ответа (`d.user.tg_id`) можно: это свой же номер, подписанный.
        """
        assert not re.search(r"(?<!\.)\btg_id\b", CODE[name]), name

    def test_every_icon_is_in_the_sprite(self):
        """Значка нет в наборе — на его месте пусто, и в консоли ни слова."""
        sprite = set(re.findall(r'id="i-([\w-]+)"', PAGE))
        for name, code in CODE.items():
            for icon in re.findall(r"""\bic\(\s*["']([\w-]+)["']""", code):
                assert icon in sprite, f"{name}: ic('{icon}') — нет id=\"i-{icon}\" в index.html"


@pytest.mark.parametrize("path", TEXTS, ids=lambda path: path.relative_to(NEXT).as_posix())
def test_no_forbidden_term(path):
    """Слово не пишем нигде — ни латиницей, ни кириллицей, ни в комментариях."""
    text = path.read_text(encoding="utf-8").casefold()
    for forbidden in ("".join(("v", "p", "n")), "".join(("в", "п", "н"))):
        assert forbidden not in text, path.name
