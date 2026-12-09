"""Вкладка «Роутеры»: парк устройств из основного приложения.

Данные лежат в Postgres основного проекта, а эта админка — отдельный процесс
со своим venv и без драйвера Postgres, да и база наружу не опубликована.
Поэтому всё идёт по HTTP на его ручки `/api/v1/fleet/*`.

Действия — опрос, активация, продление, привязка клиента — исполняет он же,
а не мы: туннель к роутеру держит его контейнер, и дотянуться до роутера может
только процесс в его сети. Мы отсюда лишь нажимаем кнопку.
"""

from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from quart import flash, jsonify, redirect, render_template, request, url_for

from src import shop_api
# Адрес API и токен читаются одним кодом на обе службы: бот ходит к нам за
# каталогом, админка — за парком, и своё чтение здесь однажды разошлось бы
# с тамошним.
from src.shop_api import fleet_config as _fleet_config

FLEET_TIMEOUT_SEC = 8
ACTION_TIMEOUT_SEC = 90
"""Активация идёт до самого роутера по SSH и занимает до минуты."""



def _explain(response: httpx.Response) -> str:
    if response.status_code == 404:
        return "Ручка парка выключена: в основном приложении пуст API_FLEET_TOKEN."
    if response.status_code == 401:
        return "Токен не подошёл: FLEET_API_TOKEN здесь и API_FLEET_TOKEN там должны совпадать."
    return f"Основное приложение ответило {response.status_code}."


async def _get(path: str) -> tuple[dict, str]:
    """Читает ручку парка. Возвращает данные и текст ошибки — одно из двух пустое."""
    base, token = _fleet_config()
    if not base or not token:
        return {}, (
            "Не заданы FLEET_API_URL и FLEET_API_TOKEN в окружении админки. "
            "Токен берётся из API_FLEET_TOKEN основного приложения."
        )

    try:
        async with httpx.AsyncClient(timeout=FLEET_TIMEOUT_SEC) as client:
            response = await client.get(
                f"{base}{path}", headers={"Authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as exc:
        return {}, f"Основное приложение не ответило: {exc}"

    if response.status_code != 200:
        return {}, _explain(response)
    try:
        return response.json(), ""
    except ValueError:
        return {}, "Основное приложение вернуло не JSON."


async def _post(path: str, payload: dict) -> tuple[dict, str]:
    base, token = _fleet_config()
    if not base or not token:
        return {}, "Не заданы FLEET_API_URL и FLEET_API_TOKEN в окружении админки."

    try:
        async with httpx.AsyncClient(timeout=ACTION_TIMEOUT_SEC) as client:
            response = await client.post(
                f"{base}{path}", json=payload, headers={"Authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as exc:
        return {}, f"Основное приложение не ответило: {exc}"

    if response.status_code != 200:
        return {}, _explain(response)
    try:
        data = response.json()
    except ValueError:
        return {}, "Основное приложение вернуло не JSON."
    # Отказ по делу — не ошибка связи: текст уже написан для человека.
    return (data, "") if data.get("ok") else ({}, data.get("error") or "Не получилось.")


async def fetch_fleet(query: str = "") -> tuple[dict, str]:
    return await _get(f"/api/v1/fleet/routers{query}")


def _args_of(url: str) -> dict:
    """Разбирает отбор из адреса, с которого пришёл POST.

    После массовой команды страница рисуется на месте, а не редиректом, и
    фильтры взять больше неоткуда: в форме их нет, они в строке запроса.
    """
    try:
        query = urlparse(url).query
    except ValueError:
        return {}
    return {key: values[0] for key, values in parse_qs(query).items() if values}


FLEET_FILTER_KEYS = ("q", "link", "client", "sub", "state", "model", "per_page", "sort", "dir")
"""Что перечисляется в адресе страницы роутеров.

Одним списком, а не перечислением в трёх местах: фильтр, забытый в ссылке
пагинации, молча сбрасывается при переходе на вторую страницу — и оператор
видит не то, что отобрал."""


def _days_from(form) -> int:
    try:
        return max(min(int(form.get("days", 30)), 3650), 1)
    except (TypeError, ValueError):
        return 30


def attach_routers_fleet_routes(admin_bp_instance, query_db_func, execute_db_func):
    async def _render_fleet(args, *, outputs=None):
        """Страница парка. `args` — отбор оператора, `outputs` — вывод команды.

        Отдельной функцией, потому что после массовой команды страницу рисуем
        сразу, а не редиректом: вывод по сорока роутерам в уведомление
        не помещается и в куку сессии тем более.
        """
        # Фильтры считает основное приложение: список и подписки лежат у него,
        # а тянуть сюда весь парк ради выборки нечего.
        params = {key: (args.get(key) or "").strip() for key in FLEET_FILTER_KEYS}
        params = {key: value for key, value in params.items() if value}
        try:
            params["page"] = str(max(1, int(args.get("page", 1) or 1)))
        except (TypeError, ValueError):
            params["page"] = "1"
        query = "?" + urlencode(params) if params else ""
        data, error = await fetch_fleet(query)
        options, _ = await _get("/api/v1/fleet/settings")
        return await render_template(
            "routers_fleet.html",
            fleet=data,
            routers=data.get("routers", []),
            fleet_error=error,
            auto_enabled=options.get("auto_enabled", False),
            support_contact=options.get("support_contact", ""),
            filters={key: args.get(key, "") or "" for key in FLEET_FILTER_KEYS},
            models=data.get("models", []),
            states=data.get("states", []),
            quick_commands=data.get("quick_commands", []),
            sort=data.get("sort", ""),
            sort_dir=data.get("dir", "desc"),
            page_sizes=data.get("page_sizes", []),
            per_page=data.get("per_page", 0),
            page=data.get("page", 1),
            pages=data.get("pages", 1),
            total=data.get("total", 0),
            outputs=outputs or [],
        )

    @admin_bp_instance.route("/routers")
    async def routers_fleet():
        return await _render_fleet(request.args)

    @admin_bp_instance.route("/routers/bulk", methods=["POST"])
    async def routers_fleet_bulk():
        """Одно действие над отмеченными строками.

        Возвращаемся к тому же отбору, откуда пришли: оператор отобрал молчащие
        фильтром, и терять отбор после каждого действия — значит отбирать
        заново по кругу.
        """
        form = await request.form
        ids = [value for value in form.getlist("ids") if value.strip().isdigit()]
        back = request.referrer or url_for("admin.routers_fleet")
        if not ids:
            await flash("Не отмечено ни одного роутера.", "danger")
            return redirect(back)

        action = (form.get("action") or "").strip()
        data, error = await _post(
            "/api/v1/fleet/routers/bulk",
            {
                "action": action,
                "ids": ids,
                "status": (form.get("status") or "").strip(),
                "days": _days_from(form),
                "command": form.get("command") or "",
                "quick": (form.get("quick") or "").strip(),
            },
        )
        if error:
            await flash(error, "danger")
        else:
            done, failed = data.get("done", 0), data.get("failed") or []
            await flash(f"Готово: {done} из {len(ids)}.", "success" if done else "danger")
            for line in failed[:10]:
                await flash(line, "danger")
            if len(failed) > 10:
                await flash(f"…и ещё {len(failed) - 10}.", "danger")

        outputs = (data or {}).get("outputs") or []
        if outputs:
            # Вывод рисуем сразу: ради него команду и запускали, а редирект
            # его потеряет. Отбор восстанавливаем из адреса, с которого пришли.
            return await _render_fleet(_args_of(back), outputs=outputs)
        return redirect(back)

    @admin_bp_instance.route("/routers/settings", methods=["POST"])
    async def routers_fleet_settings():
        form = await request.form
        _, error = await _post(
            "/api/v1/fleet/settings",
            {
                "auto_enabled": form.get("auto_enabled") == "on",
                "support_contact": (form.get("support_contact") or "").strip(),
            },
        )
        await flash(error or "Настройки сохранены.", "danger" if error else "success")
        return redirect(url_for("admin.routers_fleet"))

    async def _render_card(
        device_id: int, *, console_output: str = "", console_command: str = "", console_title: str = ""
    ):
        data, error = await _get(f"/api/v1/fleet/routers/{device_id}")
        # Клиенты для выбора при привязке. Пустой список — не беда: форма
        # переключится на ввод вручную и скажет об этом.
        clients, _ = await shop_api.clients()
        return await render_template(
            "router_card.html",
            device_id=device_id,
            card=data,
            clients=clients,
            router=data.get("router", {}),
            client=data.get("client", {}),
            # Заказ, по которому роутер уехал. Пустой словарь, а не None:
            # старая ручка его не присылает, и шаблон должен это пережить.
            order=data.get("order") or {},
            subscription=data.get("subscription", {}),
            panel_cached=data.get("panel_cached") or {},
            panel=data.get("panel", {}),
            events=data.get("events", []),
            quick_commands=data.get("quick_commands", []),
            fleet_error=error,
            console_output=console_output,
            console_command=console_command,
            # A button's answer is titled, not typed into the command line:
            # "Выполнить" would then run the title as a shell command.
            console_title=console_title,
        )

    @admin_bp_instance.route("/routers/<int:device_id>")
    async def router_card(device_id: int):
        return await _render_card(device_id)

    @admin_bp_instance.route("/routers/<int:device_id>/quick/<name>", methods=["POST"])
    async def router_quick(device_id: int, name: str):
        """Готовый вопрос роутеру по кнопке. Вывод — там же, где у консоли."""
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/quick/{name}", {})
        if error:
            await flash(error, "danger")
            return await _render_card(device_id)
        return await _render_card(
            device_id,
            console_output=data.get("output") or "(пусто)",
            console_title=data.get("command") or name,
        )

    @admin_bp_instance.route("/routers/<int:device_id>/reset", methods=["POST"])
    async def router_reset(device_id: int):
        """Возврат роутера на склад — чтобы пройти путь заказа заново."""
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/reset", {})
        if error:
            await flash(error, "danger")
        else:
            message = "Роутер сброшен на склад."
            if data.get("subscription_returned"):
                message += " Подписка вернулась в ожидание активации."
            await flash(message, "success")
        return redirect(url_for("admin.router_card", device_id=device_id))

    @admin_bp_instance.route("/routers/<int:device_id>/events")
    async def router_events(device_id: int):
        """Полный журнал устройства. В карточке остались последние строки:
        за месяц их набегают сотни, и карточка становилась лентой."""
        params = {"page": request.args.get("page", "1")}
        if request.args.get("level"):
            params["level"] = request.args["level"]
        data, error = await _get(
            f"/api/v1/fleet/routers/{device_id}/events?{urlencode(params)}"
        )
        if error:
            await flash(error, "danger")
        return await render_template(
            "router_events.html",
            device_id=device_id,
            device=data.get("device", {}),
            events=data.get("events", []),
            levels=data.get("levels", []),
            level=request.args.get("level", ""),
            page=data.get("page", 1),
            pages=data.get("pages", 1),
            total=data.get("total", 0),
            retention_days=data.get("retention_days", 0),
            fleet_error=error,
        )

    @admin_bp_instance.route("/routers/<int:device_id>/events/clear", methods=["POST"])
    async def router_events_clear(device_id: int):
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/events/clear", {})
        if error:
            await flash(error, "danger")
        else:
            await flash(f"Журнал очищен: удалено {data.get('count', 0)}.", "success")
        return redirect(url_for("admin.router_events", device_id=device_id))

    @admin_bp_instance.route("/routers/<int:device_id>/console", methods=["POST"])
    async def router_console(device_id: int):
        """Вывод показываем на той же странице, а не редиректом: он длинный,
        и при перезагрузке терялся бы вместе с ответом роутера."""
        form = await request.form
        command = (form.get("command") or "").strip()
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/console", {"command": command})
        if error:
            await flash(error, "danger")
            return await _render_card(device_id, console_command=command)
        return await _render_card(
            device_id, console_output=data.get("output") or "(пусто)", console_command=command
        )

    async def _act(device_id: int, path: str, payload: dict, ok_message: str):
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}{path}", payload)
        await flash(error or ok_message, "danger" if error else "success")
        return redirect(url_for("admin.router_card", device_id=device_id))

    @admin_bp_instance.route("/routers/<int:device_id>/panel", methods=["POST"])
    async def router_panel(device_id: int):
        """Веб-панель роутера.

        Проксирует её основное приложение и будет проксировать дальше: туннель
        держит его контейнер `frpc`, и до роутера отсюда не дотянуться никак.
        Переехал вход — оно выдаёт разовую ссылку, а мы отправляем по ней браузер.
        Вход в его админку для этого не нужен.
        """
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/panel-ticket", {})
        if error:
            await flash(error, "danger")
            return redirect(url_for("admin.router_card", device_id=device_id))
        return redirect(data.get("url") or url_for("admin.router_card", device_id=device_id))

    @admin_bp_instance.route("/routers/<int:device_id>/terminal", methods=["POST"])
    async def router_terminal(device_id: int):
        """Живой терминал роутера — тем же путём, что и панель.

        Нужен там, где разовой команды мало: `top`, `logread -f`, `vi` и всё,
        что ждёт ввода. Открывается в новой вкладке и живёт десять минут.
        """
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/terminal-ticket", {})
        if error:
            await flash(error, "danger")
            return redirect(url_for("admin.router_card", device_id=device_id))
        return redirect(data.get("url") or url_for("admin.router_card", device_id=device_id))

    # ── Списки доменов ────────────────────────────────────────────────────────

    async def _render_lists(imported: dict | None = None, query: str = ""):
        """Собирает страницу списков.

        `imported` — то, что приехало по ссылке и ещё не сохранено: его надо
        показать в поле, чтобы человек увидел, что именно заменит его правку.
        `query` — поиск по собранным спискам: есть ли домен или IP и откуда.
        """
        data, error = await _get("/api/v1/fleet/lists")
        history = {}
        lookup, lookup_error = {}, ""
        if query:
            lookup, lookup_error = await _get(f"/api/v1/fleet/lists/lookup?{urlencode({'q': query})}")
        if not error:
            # Виды — как их зовёт основное приложение. Здесь стояли «domain»
            # и «ip» с тех пор, как списки переименовали (31 августа 2026):
            # ручка отвечала «не найдено», и история правок не показывалась
            # вовсе — а с ней и кнопка «Вернуть».
            for kind in ("proxy_domain", "proxy_ip"):
                got, _ = await _get(f"/api/v1/fleet/lists/manual/{kind}/history")
                history[kind] = got.get("revisions") or []
        return await render_template(
            "domain_lists.html",
            history=history,
            imported=imported or {},
            fleet_error=error,
            sources=data.get("sources") or [],
            manual=data.get("manual") or {},
            last_build=data.get("last_build"),
            files=data.get("files") or [],
            config=data.get("config") or {},
            poll_intervals=data.get("poll_intervals") or [],
            query=query,
            lookup=lookup,
            lookup_error=lookup_error,
        )

    @admin_bp_instance.route("/lists")
    async def domain_lists_page():
        """Источники, свой список и итог прошлой сборки.

        Всё считает основное приложение: сборка идёт в его worker'е, а списки
        отдаются с его домена. Здесь только экран.
        """
        return await _render_lists(query=(request.args.get("q") or "").strip()[:300])

    @admin_bp_instance.route("/lists/own/<kind>/<action>", methods=["POST"])
    async def domain_own_change(kind: str, action: str):
        """Одна строка в свой список или из него — из результатов поиска.
        Возвращаемся к тому же поиску: оператор смотрит, что вышло."""
        from web_admin.run import current_user

        form = await request.form
        query = (form.get("q") or "").strip()
        _, error = await _post(
            f"/api/v1/fleet/lists/own/{kind}/{action}",
            {"value": form.get("value") or "", "author": getattr(current_user, "username", "") or ""},
        )
        if error:
            await flash(error, "danger")
        else:
            await flash(
                ("Добавлено в свой список" if action == "add" else "Убрано из своего списка")
                + " — в файл попадёт со следующей сборкой или по «Собрать сейчас».",
                "success",
            )
        return redirect(url_for("admin.domain_lists_page", q=query) + "#lookup")

    @admin_bp_instance.route("/lists/sources", methods=["POST"])
    async def domain_source_add():
        form = await request.form
        _, error = await _post(
            "/api/v1/fleet/lists/sources",
            {
                "url": (form.get("url") or "").strip(),
                "title": (form.get("title") or "").strip(),
                "kind": (form.get("kind") or "domain").strip(),
            },
        )
        await flash(error or "Источник добавлен.", "danger" if error else "success")
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/lists/sources/<int:source_id>/<action>", methods=["POST"])
    async def domain_source_action(source_id: int, action: str):
        if action not in ("toggle", "delete"):
            return redirect(url_for("admin.domain_lists_page"))
        _, error = await _post(f"/api/v1/fleet/lists/sources/{source_id}/{action}", {})
        if error:
            await flash(error, "danger")
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/lists/manual/<kind>", methods=["POST"])
    async def domain_manual_save(kind: str):
        """Сохраняет свой список. Автора берём из сессии — журнала действий нет,
        а «кто добавил домен» спросят первым делом."""
        from web_admin.run import current_user

        form = await request.form
        data, error = await _post(
            f"/api/v1/fleet/lists/manual/{kind}",
            {"body": form.get("body") or "", "author": getattr(current_user, "username", "") or ""},
        )
        if error:
            await flash(error, "danger")
        else:
            added, removed = data.get("added", 0), data.get("removed", 0)
            changed = f" (+{added} / −{removed})" if (added or removed) else " (без изменений)"
            await flash(
                f"Сохранено, строк принято: {data.get('accepted', 0)}{changed}.", "success"
            )
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/lists/config", methods=["POST"])
    async def domain_lists_config():
        form = await request.form
        _, error = await _post(
            "/api/v1/fleet/lists/config",
            {key: (form.get(key) or "") for key in (
                "lists_auto_enabled", "lists_poll_interval_min", "lists_local_dir",
                "lists_s3_bucket", "lists_s3_endpoint",
                "lists_s3_region", "lists_s3_prefix", "lists_s3_access_key",
                "lists_s3_secret_key",
            )},
        )
        await flash(error or "Настройки сохранены.", "danger" if error else "success")
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/lists/manual/<kind>/import", methods=["POST"])
    async def domain_manual_import(kind: str):
        """Перенос своего списка из файла по ссылке — для переезда с GitHub.

        Сразу не сохраняем: показываем в поле, что приехало. Молча подменить
        чужим файлом то, что человек правил руками, нельзя.
        """
        form = await request.form
        data, error = await _post(
            f"/api/v1/fleet/lists/manual/{kind}/import", {"url": form.get("url", "")}
        )
        if error:
            await flash(error, "danger")
            return redirect(url_for("admin.domain_lists_page"))
        await flash(
            f"Загружено строк: {data.get('lines', 0)}. Проверьте и сохраните.", "success"
        )
        return await _render_lists(imported={kind: data.get("body", "")})

    @admin_bp_instance.route("/lists/manual/<kind>/restore/<int:revision_id>", methods=["POST"])
    async def domain_manual_restore(kind: str, revision_id: int):
        _, error = await _post(f"/api/v1/fleet/lists/manual/{kind}/restore/{revision_id}", {})
        await flash(error or "Список возвращён к прежней версии.", "danger" if error else "success")
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/lists/build", methods=["POST"])
    async def domain_lists_build():
        data, error = await _post("/api/v1/fleet/lists/build", {})
        if error or not data.get("ok"):
            await flash(error or data.get("error") or "Сборка не удалась.", "danger")
        else:
            failed = data.get("failed_sources") or 0
            note = f", источников не ответило: {failed}" if failed else ""
            if data.get("skipped"):
                # Ничего не менялось: списки на диске прежние, и это не отказ.
                await flash(
                    f"Ничего не изменилось — списки прежние: доменов "
                    f"{data.get('domains', 0)}, подсетей {data.get('ips', 0)}.",
                    "success",
                )
            else:
                await flash(
                    f"Собрано: доменов {data.get('domains', 0)}, "
                    f"подсетей {data.get('ips', 0)}{note}.",
                    "warning" if failed else "success",
                )
        return redirect(url_for("admin.domain_lists_page"))

    @admin_bp_instance.route("/routers/<int:device_id>/ssh-password", methods=["POST"])
    async def router_ssh_password(device_id: int):
        """Пароль root — по кнопке, ответом на запрос страницы.

        Отдаём JSON, а не рисуем в карточке: пароль не должен лежать в HTML
        у всех, кто открыл список. Считает его основное приложение — соль
        только у него.
        """
        data, error = await _post(f"/api/v1/fleet/routers/{device_id}/ssh-password", {})
        if error:
            return jsonify({"ok": False, "error": error}), 502
        return jsonify({"ok": True, "password": data.get("password") or ""})

    @admin_bp_instance.route("/users/<int:telegram_id>/routers.json")
    async def client_routers_json(telegram_id: int):
        """Роутеры клиента для модальной карточки.

        Карточка рисуется на стороне браузера и данные берёт запросами, поэтому
        отдаём JSON. Ошибку возвращаем текстом в том же ответе — модалка покажет
        её в своём блоке и не станет молча пустой.
        """
        data, error = await shop_api.client_routers(telegram_id)
        return jsonify(
            {
                "ok": not error,
                "error": error,
                "routers": data.get("routers", []),
                "free": data.get("free", []),
                "subscription": data.get("subscription", {}),
                "panel_used_bytes": data.get("panel_used_bytes"),
                # Заказы и контакты клиента: карточка собирает всё о человеке
                # в одном месте. Со старой ручкой их нет — карточка это переживёт.
                "orders": data.get("orders", []),
                "client": data.get("client", {}),
            }
        )

    @admin_bp_instance.route("/users/<int:telegram_id>/router/bind", methods=["POST"])
    async def client_router_bind(telegram_id: int):
        """Привязка роутера из карточки клиента.

        Та же операция, что в карточке роутера и в заказе, но со стороны
        человека: оператор чаще открывает клиента, чем ищет устройство по MAC.
        """
        form = await request.form
        data, error = await _post(
            f"/api/v1/fleet/clients/{telegram_id}/routers",
            {"mac": (form.get("mac") or "").strip(), "model": (form.get("model") or "").strip()},
        )
        await flash(error or f"Роутер {data.get('mac', '')} привязан.", "danger" if error else "success")
        return redirect(url_for("admin.user_details", telegram_id=telegram_id))

    @admin_bp_instance.route("/users/<int:telegram_id>/router/<int:device_id>/unbind", methods=["POST"])
    async def client_router_unbind(telegram_id: int, device_id: int):
        _, error = await _post(
            f"/api/v1/fleet/clients/{telegram_id}/routers/{device_id}/unbind", {}
        )
        await flash(error or "Роутер отвязан.", "danger" if error else "success")
        return redirect(url_for("admin.user_details", telegram_id=telegram_id))

    @admin_bp_instance.route("/routers/<int:device_id>/poll", methods=["POST"])
    async def router_poll(device_id: int):
        return await _act(device_id, "/poll", {}, "Показания обновлены.")

    @admin_bp_instance.route("/routers/<int:device_id>/activate", methods=["POST"])
    async def router_activate(device_id: int):
        form = await request.form
        days = _days_from(form)
        return await _act(device_id, "/activate", {"days": days}, f"Роутер активирован на {days} дн.")

    @admin_bp_instance.route("/routers/<int:device_id>/extend", methods=["POST"])
    async def router_extend(device_id: int):
        form = await request.form
        days = _days_from(form)
        return await _act(device_id, "/extend", {"days": days}, f"Срок продлён на {days} дн.")

    @admin_bp_instance.route("/routers/<int:device_id>/secure", methods=["POST"])
    async def router_secure(device_id: int):
        return await _act(device_id, "/secure", {}, "Роутер переведён на вход только по ключу.")

    @admin_bp_instance.route("/routers/<int:device_id>/resend", methods=["POST"])
    async def router_resend(device_id: int):
        return await _act(device_id, "/resend", {}, "Ссылка подписки отправлена роутеру заново.")

    @admin_bp_instance.route("/routers/<int:device_id>/bind", methods=["POST"])
    async def router_bind(device_id: int):
        form = await request.form
        return await _act(
            device_id, "/bind", {"client": form.get("client", "")}, "Клиент привязан."
        )

    @admin_bp_instance.route("/routers/<int:device_id>/unbind", methods=["POST"])
    async def router_unbind(device_id: int):
        return await _act(device_id, "/unbind", {}, "Клиент отвязан.")
