"""Приложение внутри Telegram: каталог, профиль, роутер, продление.

Данные берутся из тех же обработчиков, которыми живёт бот
(`api/routes/catalog_api.py`), — здесь только вход и оболочка. Дублировать
их логику нельзя: разъехавшись, экран бота и экран приложения показывали бы
клиенту разные вещи про один и тот же заказ.

Вход отличается принципиально. Каталожные ручки закрыты служебным токеном
и принимают `tg_id` параметром — так ходит бот, процесс, которому мы верим.
Из браузера так нельзя: токен уехал бы клиенту, а `tg_id` подставил бы
кто угодно. Поэтому здесь `tg_id` берётся исключительно из подписи Telegram
и подставляется в вызовы сам.
"""

from __future__ import annotations

from pathlib import Path

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_session, get_transaction
from api.routes import care_api, catalog_api
from core.config import settings
from core.services import landing as landing_service
from core.services import settings_service
from core.services.miniapp_auth import InitDataError, TelegramUser, parse_init_data

log = structlog.get_logger("api.miniapp")

router = APIRouter(prefix="/app", tags=["miniapp"], include_in_schema=False)

INIT_DATA_HEADER = "X-Telegram-Init-Data"

SHARE_TEXT = (
    "Titan Routers — роутер с доступом к зарубежным сервисам на весь дом. "
    "Приезжает настроенным: включил в розетку — и всё работает."
)
"""Что уходит другу вместе со ссылкой из кнопки «Порекомендовать».

Одна фраза о том, что это и зачем, без цен: цены меняются, а пересланное
сообщение живёт в чате годами."""


async def current_user(
    init_data: str = Header(default="", alias=INIT_DATA_HEADER),
) -> TelegramUser:
    """Кто открыл приложение. Единственный источник `tg_id` во всём модуле."""
    if not settings.miniapp.is_configured:
        # Не настроено — ручки как будто нет. Иначе выключенная возможность
        # молча отвечала бы всем, кто нашёл адрес.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")

    try:
        user = parse_init_data(
            init_data,
            bot_token=settings.miniapp.bot_token.get_secret_value(),
            max_age_sec=settings.miniapp.init_data_max_age_sec,
        )
    except InitDataError as exc:
        log.info("miniapp.entry_rejected", reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc

    if not settings.miniapp.is_allowed(user.tg_id):
        # Обкатка: список закрыт, и отказ должен быть внятным — иначе первый же
        # позванный на тест решит, что приложение сломано.
        log.info("miniapp.not_in_allowlist", tg_id=user.tg_id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Приложение пока открыто не всем.",
        )
    return user


PAGE_FILE = Path(__file__).resolve().parents[1] / "static" / "miniapp" / "index.html"
"""Оболочка лежит файлом рядом со стилями и скриптом, а не строкой в модуле.

Тридцать килобайт разметки внутри Python — это ни подсветки, ни поиска, ни
внятного `git diff`, зато обязательное экранирование фигурных скобок, на
котором ломается любой объект в JavaScript.
"""

NEXT_PAGE_FILE = Path(__file__).resolve().parents[1] / "static" / "miniapp2" / "index.html"
"""Новая оболочка. Лежит рядом со старой, а не вместо неё.

Новая пока умеет меньше: заказ в ней не оформить, а заказ и доставку не
оплатить — эти кнопки ведут в бот, а из заказов виден только последний.
Продление в ней есть. Заменить файл значило бы отнять остальное у клиентов
в день выката. Поэтому её сначала обкатывают по своему адресу, а на `/app`
пускают переключателем.
"""


def _shell(page: Path) -> Response:
    """Отдать оболочку. Одна на обе версии, чтобы условия входа не разъехались."""
    if not settings.miniapp.is_configured:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    # Страницу не кэшировать: сами файлы версионированы в её адресах, но
    # если встроенный браузер запомнит саму страницу, он будет тянуть по ней
    # прошлые версии скрипта и стилей ещё долго после выката.
    return FileResponse(
        page,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get("")
@router.get("/")
async def app_page() -> Response:
    """Оболочка приложения. Пускаем всех: данных здесь нет.

    Проверять вход на странице бессмысленно — она статическая, а подпись
    появляется только в браузере Telegram. Всё, что стоит денег и знает про
    клиента, лежит за `/app/api/*`, и там вход обязателен.

    Какую из двух оболочек отдать, решает `MINIAPP_PAGE`. Все кнопки бота
    ведут сюда, поэтому переключение и откат — одна строка в `.env` и
    перезапуск api, а не выкат бота: бот ставится на хост отдельно.
    """
    return _shell(NEXT_PAGE_FILE if settings.miniapp.page == "v2" else PAGE_FILE)


@router.get("/v2")
@router.get("/v2/")
async def app_page_next() -> Response:
    """Новая оболочка по своему адресу — чтобы обкатать её до переключения.

    Тестерам раздают прямую ссылку на `/app/v2`: подпись и список допущенных
    те же, а клиенты на `/app` ничего не замечают. Выключенное приложение
    прячет и этот адрес — иначе обкатка шла бы мимо выключателя.
    """
    return _shell(NEXT_PAGE_FILE)


@router.get("/logo")
async def logo(session: AsyncSession = Depends(get_session)) -> Response:
    """Знак для заставки — тот же, что показывает витрина.

    Отдельным адресом, а не ссылкой на файл в разметке: логотип настраивается
    в админке, и приложение с зашитым `/static/logo.svg` показывало бы старый
    знак, пока сайт показывает новый. Заставка рисуется до первого запроса
    к данным, поэтому спросить адрес заранее ей негде — отсюда перенаправление.
    """
    from api.routes import landing as landing_route

    target = await landing_service.logo_url(session, landing_route.logo_fallback())
    return RedirectResponse(target, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/api/home")
async def home(
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Профиль: кто это, что с подпиской, есть ли роутер, последние заказы.

    Состояние подписки берём у ручки продления, а не считаем заново: она уже
    отвечает и «есть ли клиент», и сроком, и делает это ровно так, как экран
    продления. Своим запросом мы завели бы второй источник правды про одно
    и то же число.
    """
    state = await catalog_api.renew_state(tg_id=user.tg_id, session=session)
    available = await catalog_api.my_router_available(tg_id=user.tg_id, session=session)
    orders = (
        await catalog_api.list_orders(tg_id=user.tg_id, limit=5, session=session)
        if state.get("has_client")
        else {"orders": []}
    )

    return {
        "user": {
            "tg_id": user.tg_id,
            "name": user.display_name,
            "username": user.username,
        },
        "has_client": bool(state.get("has_client")),
        "subscription": state.get("subscription") or {},
        "router_available": bool(available.get("show")),
        "orders": orders.get("orders", []),
        # Контакт поддержки — для кнопки настроек в шапке: поддержка должна
        # быть под рукой с любого экрана, а не только с экрана роутера.
        "support": landing_service.support_handle(
            await settings_service.get_str(session, "support.contact")
        ),
        "support_url": landing_service.support_url(
            await settings_service.get_str(session, "support.contact")
        ),
        # Ссылка «порекомендовать» — их же реферальная: `?start=<tg_id>` бот
        # записывает в invited_by, и приглашение засчитывается его механикой,
        # а не новой. Пустая, если имя бота не задано, — кнопки тогда нет.
        "share": {"url": landing_service.bot_link(str(user.tg_id)), "text": SHARE_TEXT},
    }


@router.get("/api/catalog")
async def catalog(
    _: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Витрина. `include_hidden` передаём явно: у обработчика это значение
    из `Query(...)`, и без него в выборку уехал бы сам объект параметра."""
    return await catalog_api.list_products(session=session, include_hidden=False)


@router.get("/api/pitch")
async def pitch(
    _: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Продающая часть каталога: заголовок, выгоды, шаги, вопросы, тарифы.

    Это ровно то же, чем живёт витрина (`core/services/landing.py`), и берётся
    оттуда целиком. Написать для приложения свой текст значило бы завести
    второй набор обещаний: поправив цену или условие на сайте, оператор
    оставил бы в приложении прежние — и клиент увидел бы разные вещи в двух
    местах об одном товаре.
    """
    content = await landing_service.page_content(session)
    # Всё, что нужно только сайту (иконки, адрес бота, картинка шапки),
    # наружу не тащим: приложение уже внутри бота и открыто с телефона.
    return {
        "hero_title": content.get("hero_title", ""),
        "hero_subtitle": content.get("hero_subtitle", ""),
        "value": content.get("value", []),
        "products": content.get("products", []),
        "plans": content.get("plans", []),
        "steps": content.get("steps", []),
        "features": content.get("features", []),
        "faq": content.get("faq", []),
        "support_contact": content.get("support_contact", ""),
    }


@router.get("/api/plans")
async def plans(
    _: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Сроки подписки для экрана покупки.

    Срок выбирается вместе с роутером и входит в стоимость заказа — так это
    описано на витрине и так считает `orders/quote`. Без выбора заказ уходил
    бы с одним роутером, и клиент получил бы устройство без подписки.
    """
    return await catalog_api.list_plans(session=session, include_hidden=False)


@router.get("/api/router")
async def my_router(
    device_id: int = 0,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Экран роутера — тот же, что в боте, вплоть до срока из панели."""
    data = await catalog_api.my_router(
        tg_id=user.tg_id, device_id=device_id, session=session
    )
    # Адрес поддержки кладём сюда же: кнопка «написать» нужна именно на этом
    # экране — за помощью идут, когда роутер не работает. Отдельным запросом
    # ради одной строки экран бы ждал дважды.
    contact = await settings_service.get_str(session, "support.contact")
    data["support"] = landing_service.support_handle(contact)
    data["support_url"] = landing_service.support_url(contact)
    # Панель роутера и инструкция открываются только из домашней сети клиента:
    # адрес локальный, снаружи его не существует. Отдаём его вместе с экраном,
    # а предупреждение о сети пишет само приложение — там оно рядом с кнопкой.
    data["panel_url"] = landing_service.ROUTER_PANEL_URL
    return data


@router.post("/api/router/reboot")
async def router_reboot(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Перезагрузка своего роутера. Чужой не перезагрузить: обработчик ищет
    устройство среди принадлежащих этому клиенту, а клиент — из подписи."""
    return await catalog_api.my_router_reboot(payload=_signed(payload, user), session=session)


@router.get("/api/router/nodes")
async def router_nodes(
    device_id: int = 0,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Узлы, которые есть на роутере, и выбранный из них.

    Отдельным запросом, а не в составе экрана: список читается с самого
    устройства по туннелю, и это до пятнадцати секунд. Приложив его к экрану,
    мы заставили бы ждать столько же и того, кто зашёл посмотреть срок
    подписки.

    `device_id` обязателен для клиента с двумя роутерами: без него бралось
    последнее по номеру устройство, и на экране старого роутера показывалось
    состояние нового — включён доступ или выключен, какой сервер выбран.
    Нажатие при этом уходило на правильный роутер, а прочитанное перед
    нажатием было чужим. Владение всё равно проверяет обработчик, и чужой
    номер отсюда роутер не откроет.
    """
    return await catalog_api.my_router_nodes(
        tg_id=user.tg_id, device_id=device_id, session=session
    )


@router.post("/api/router/node")
async def router_select_node(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Выбор узла. Чужой роутер не тронуть: клиент берётся из подписи входа."""
    return await catalog_api.my_router_select_node(
        payload=_signed(payload, user), session=session
    )


@router.post("/api/router/service")
async def router_service(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Включение и выключение сервиса доступа на своём роутере."""
    return await catalog_api.my_router_service(payload=_signed(payload, user), session=session)


@router.get("/api/router/wifi")
async def router_wifi(
    response: Response,
    device_id: int = 0,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Сети и пароль Wi-Fi своего роутера. Ответ с паролем не кэшируется
    нигде по дороге: ни прокси, ни браузер Telegram не должны его хранить."""
    response.headers["Cache-Control"] = "no-store"
    return await care_api.my_router_wifi(tg_id=user.tg_id, device_id=device_id, session=session)


@router.post("/api/router/wifi")
async def router_wifi_change(
    payload: dict,
    response: Response,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Новый пароль Wi-Fi. Роутер ищется среди принадлежащих клиенту из подписи."""
    response.headers["Cache-Control"] = "no-store"
    return await care_api.my_router_wifi_change(payload=_signed(payload, user), session=session)


@router.get("/api/router/devices")
async def router_devices(
    device_id: int = 0,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Кто сейчас в домашней сети."""
    return await care_api.my_router_devices(tg_id=user.tg_id, device_id=device_id, session=session)


@router.post("/api/router/site-check")
async def router_site_check(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Почему сайт может не открываться."""
    return await care_api.my_router_site_check(payload=_signed(payload, user), session=session)


@router.post("/api/router/site-request")
async def router_site_request(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Просьба разобраться с сайтом — уходит оператору."""
    return await care_api.my_router_site_request(payload=_signed(payload, user), session=session)


@router.get("/api/renew")
async def renew_state(
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Сроки и цены продления."""
    return await catalog_api.renew_state(tg_id=user.tg_id, session=session)


@router.post("/api/renew")
async def renew_start(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Ссылка на оплату продления.

    `tg_id` берётся из подписи и затирает то, что прислал браузер: иначе
    подставив чужой номер, можно было бы оплатить чужую подписку — или,
    что хуже, увидеть в ответе чужую платёжную ссылку.
    """
    return await catalog_api.renew_start(payload=_signed(payload, user), session=session)


def _signed(payload: dict | None, user: TelegramUser) -> dict:
    """Тело запроса с личностью из подписи вместо присланной браузером.

    Единственное место, где `tg_id` попадает в каталожные ручки. Возьми мы
    его из тела, подставивший чужой номер оплатил бы чужую подписку — или,
    что хуже, увидел бы в ответе чужую платёжную ссылку с адресом доставки.
    """
    safe = dict(payload or {})
    safe["tg_id"] = user.tg_id
    safe["username"] = user.username
    safe["first_name"] = user.first_name
    return safe


@router.get("/api/orders")
async def orders(
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Все заказы клиента, а не пять последних: экран заказов — отдельный."""
    return await catalog_api.list_orders(tg_id=user.tg_id, limit=50, session=session)


@router.get("/api/orders/{order_id}")
async def order_card(
    order_id: int,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Карточка заказа. Чужой не покажется: обработчик сверяет владельца
    по `tg_id`, а он приходит из подписи."""
    return await catalog_api.order_card(order_id=order_id, tg_id=user.tg_id, session=session)


@router.post("/api/orders/{order_id}/pay")
async def order_pay(
    order_id: int,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Свежая ссылка на оплату заказа: прежняя живёт пятнадцать минут,
    а клиент возвращается к заказу и через час."""
    return await catalog_api.order_payment_link(
        order_id=order_id, payload={"tg_id": user.tg_id}, session=session
    )


@router.post("/api/orders/{order_id}/delivery-payment")
async def order_delivery_pay(
    order_id: int,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Свежая ссылка на оплату доставки.

    Доставка — отдельный счёт: её цену называет оператор после оформления,
    и в стоимость заказа она не входит. В чате кнопка была с самого начала,
    а в приложении клиент видел цену перевозки и не мог её оплатить —
    оставалось выйти в переписку и искать там сообщение оператора.
    """
    return await catalog_api.delivery_payment_link(
        order_id=order_id, payload={"tg_id": user.tg_id}, session=session
    )


@router.get("/api/delivery")
async def delivery(
    _: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Скорости доставки и перевозчики для экрана оформления."""
    return await catalog_api.delivery_options(session=session)


@router.post("/api/validate")
async def validate(
    payload: dict,
    _: TelegramUser = Depends(current_user),
) -> dict:
    """Проверка одного поля заказа теми же правилами, что у бота.

    Повторять их в браузере нельзя: разъехавшись, они пропустят телефон,
    на который потом не дозвонится перевозчик.
    """
    return await catalog_api.validate_field(payload=payload)


@router.post("/api/orders/quote")
async def order_quote(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Суммы до оформления — экран подтверждения. Клиента не заводит."""
    return await catalog_api.quote_order(payload=_signed(payload, user), session=session)


@router.post("/api/orders")
async def order_create(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_transaction),
) -> dict:
    """Оформление заказа и ссылка на оплату."""
    return await catalog_api.create_order(payload=_signed(payload, user), session=session)


@router.post("/api/router/update")
async def router_update(
    payload: dict,
    user: TelegramUser = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Просит роутер обновиться, не дожидаясь суточного круга.

    Номер устройства приходит из кнопки, но чужой роутер обновить нельзя:
    обработчик ищет устройство среди принадлежащих этому клиенту.
    """
    return await catalog_api.my_router_update(payload=_signed(payload, user), session=session)
