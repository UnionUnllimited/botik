/*
 * Titan — мини-апп Telegram: каркас, вкладки, листы, витрина и помощь.
 *
 * Цены, модели, сроки, вопросы и контакты приходят с сервера (/app/api/*), статические тексты
 * (шаги подключения, памятка, заводские значения) — из content.js. Вне Telegram сервер не спрашиваем:
 * подписи входа нет, и витрина показывает пример из content.js с пометкой.
 * Вкладка «Роутер» живёт в router.js и подключается через Titan.views.router: этот файл
 * выполняется раньше, поэтому запуск ждёт DOMContentLoaded — к нему router.js уже загружен.
 */
(() => {
  'use strict';

  document.documentElement.classList.add('js');

  const C = window.TITAN;
  const API = window.TitanAPI;
  const tg = window.Telegram && window.Telegram.WebApp;
  // В обычном браузере скрипт Telegram тоже создаёт WebApp, но с platform = 'unknown' и без подписи
  const inTg = !!(tg && ((tg.platform && tg.platform !== 'unknown') || tg.initData));
  const can = (version) => {
    try { return inTg && typeof tg.isVersionAtLeast === 'function' && tg.isVersionAtLeast(version); } catch (e) { return false; }
  };
  const reducedMotion = () => !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // Всё, что пришло с сервера, роутера или из Telegram, попадает в разметку только через esc()
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ESC[c]);
  // Типографика: короткие предлоги, союзы и числа не висят в конце строки («В / цену»),
  // тире не начинает строку, короткое название в «ёлочках» не рвётся («Мой / роутер»).
  // Без lookbehind (старые iOS), поэтому короткие слова — в два прохода: «а не за» идут подряд.
  const SHORT = /(^|[\s(«])([а-яё]{1,2}|для|при|без|под|над|про|или|\d+) (?=\S)/gi;
  const typo = (s) => String(s)
    .replace(SHORT, '$1$2\u00a0').replace(SHORT, '$1$2\u00a0')
    .replace(/ ([—–]) /g, '\u00a0$1 ')
    .replace(/«[^»<]{1,24}»/g, (m) => m.replace(/ /g, '\u00a0'));
  // Видимый текст: экранировать и поправить переносы. В атрибуты — только esc.
  const tx = (s) => typo(esc(s));
  const ic = (name, cls = '') => `<svg class="ic${cls ? ' ' + cls : ''}" aria-hidden="true" focusable="false"><use href="#i-${name}"></use></svg>`;
  const mono = (s) => `<span class="mono">${esc(s)}</span>`;
  const plural = API ? API.plural : (n, a) => a;

  // Хранилище: в приватном режиме или в превью localStorage может бросать исключение
  const store = {
    get(key, fallback) {
      try { const v = window.localStorage.getItem(key); return v == null ? fallback : JSON.parse(v); } catch (e) { return fallback; }
    },
    set(key, value) {
      try { window.localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* не запомним — не страшно */ }
    }
  };

  if (!C || !API) {
    // content.js или api.js не загрузились: показываем объяснение вместо пустого экрана
    document.documentElement.classList.remove('js');
    return;
  }

  /* ───────────── Форматы ───────────── */

  // Деньги с сервера — строки «6900.00»; в pitch — уже готовые «6 900 ₽». Число достаём из обоих.
  const toNum = (v) => {
    if (typeof v === 'number') return v;
    const n = parseFloat(String(v == null ? '' : v).replace(/[\s\u00a0\u202f₽]/g, '').replace(',', '.'));
    return Number.isFinite(n) ? n : NaN;
  };
  // Как core.texts.money в боте: неразрывный пробел между тысячами, копейки — обе или ни одной
  function money(value, currency) {
    const n = toNum(value);
    if (!Number.isFinite(n)) return '';
    const cents = Math.abs(n % 1) > 0.0000001 ? 2 : 0;
    const text = n.toLocaleString('ru-RU', { minimumFractionDigits: cents, maximumFractionDigits: cents })
      .replace(/[\s\u202f]/g, '\u00a0');
    return text + '\u00a0' + (!currency || currency === 'RUB' ? '₽' : currency);
  }
  const num = (n) => Math.round(n).toLocaleString('ru-RU').replace(/[\s\u202f]/g, '\u00a0');

  // Даты — по Москве: срок подписки и время показаний сервер считает по UTC, клиент живёт по МСК
  const MSK = 'Europe/Moscow';
  const mkFmt = (o) => { try { return new Intl.DateTimeFormat('ru-RU', Object.assign({ timeZone: MSK }, o)); } catch (e) { return new Intl.DateTimeFormat('ru-RU', o); } };
  const fDay = mkFmt({ day: 'numeric', month: 'long' });
  const fDayY = mkFmt({ day: 'numeric', month: 'long', year: 'numeric' });
  const fTime = mkFmt({ hour: '2-digit', minute: '2-digit' });
  const fYear = mkFmt({ year: 'numeric' });
  const fKey = mkFmt({ year: 'numeric', month: '2-digit', day: '2-digit' });
  const parseDate = (s) => {
    if (!s) return null;
    const d = new Date(s);
    return Number.isNaN(d.getTime()) ? null : d;
  };
  // «14 ноября», а для другого года — «1 февраля 2027 г.»
  const dayMonth = (d) => (fYear.format(d) === fYear.format(new Date()) ? fDay.format(d) : fDayY.format(d));
  // Полные сутки до конца, округление вниз — как считает сервер для напоминаний
  const daysLeft = (d) => Math.floor((d.getTime() - Date.now()) / 86400000);
  function ago(d) {
    const min = Math.max(0, Math.round((Date.now() - d.getTime()) / 60000));
    if (min < 1) return 'только что';
    if (min < 60) return `${min} мин назад`;
    const h = Math.floor(min / 60);
    if (h < 24) return `${h} ч назад`;
    const days = Math.floor(h / 24);
    return days === 1 ? 'вчера' : `${days} ${plural(days, 'день', 'дня', 'дней')} назад`;
  }
  // «сегодня в 13:32», «вчера в 00:02», «11 октября в 21:30» — по Москве
  function seenAt(d) {
    const key = fKey.format(d), today = fKey.format(new Date()), yest = fKey.format(new Date(Date.now() - 86400000));
    const t = fTime.format(d);
    if (key === today) return `сегодня в ${t}`;
    if (key === yest) return `вчера в ${t}`;
    return `${dayMonth(d)} в ${t}`;
  }
  function duration(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    if (d > 0) return h ? `${d} дн. ${h} ч` : `${d} дн.`;
    if (h > 0) return m ? `${h} ч ${m} мин` : `${h} ч`;
    return `${Math.max(1, m)} мин`;
  }
  function bytes(n) {
    let v = Math.max(0, Number(n) || 0);
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    const digits = v < 10 && i > 0 ? 1 : 0;
    return v.toLocaleString('ru-RU', { maximumFractionDigits: digits, minimumFractionDigits: 0 }) + '\u00a0' + units[i];
  }

  // Ссылки с сервера (поддержка, оплата, бот, панель) — только http(s): javascript: и прочее не пускаем
  const safeUrl = (u) => (typeof u === 'string' && /^https?:\/\/[^\s"'<>]+$/i.test(u.trim()) ? u.trim() : '');
  const safeImg = (u) => (typeof u === 'string' && /^\/(?!\/)[^\s"'<>]*$/.test(u.trim()) ? u.trim() : safeUrl(u));

  /* ───────────── Состояние ───────────── */

  const S = {
    auth: API.hasAuth(),   // есть подпись Telegram — можно спрашивать сервер
    home: null,
    homeErr: null,
    shop: null,            // { products, plans, faq, example }
    shopErr: null,
    plan: null,
    ctype: ((C.connectionTypes || [])[1] || (C.connectionTypes || [])[0] || {}).id
  };

  // Маленькая шина событий: router.js сообщает о новых данных роутера, главная перерисовывает карточку
  const bus = {};
  const on = (ev, fn) => { (bus[ev] = bus[ev] || []).push(fn); };
  const emit = (ev, data) => (bus[ev] || []).forEach((fn) => {
    try { fn(data); } catch (e) { if (window.console) console.error(e); }
  });

  // Ссылка на бота: имя берём из home.share.url или из buy_url витрины — один источник с сервером.
  // Вне Telegram — из content.js (там сервер не спросить).
  function botBase() {
    const fromUrl = (u) => {
      const m = /^https:\/\/t\.me\/([A-Za-z0-9_]{3,64})(?:[/?]|$)/.exec(safeUrl(u));
      return m ? 'https://t.me/' + m[1] : '';
    };
    if (!S.auth) return C.bot ? 'https://t.me/' + encodeURIComponent(C.bot) : '';
    const h = S.home && S.home.share;
    const a = fromUrl(h && h.url);
    if (a) return a;
    const p = S.shop && S.shop.products.find((x) => fromUrl(x.buyUrl));
    return p ? fromUrl(p.buyUrl) : '';
  }
  const botLink = (start) => { const b = botBase(); return b ? b + (start ? '?start=' + encodeURIComponent(start) : '') : ''; };
  function supportLink(extra) {
    if (!S.auth) return C.support ? 'https://t.me/' + encodeURIComponent(C.support) : '';
    return safeUrl(S.home && S.home.support_url) || safeUrl(extra) || '';
  }
  /* ───────────── Срок и владелец ───────────── */

  // Срок роутера — из панели (router.until): ok | soon | expired | unknown. Один расчёт на героя,
  // блок «Подписка» и карточку главной — иначе вкладки спорили бы друг с другом.
  // «Закончилась» решает сервер (active — по его часам): часы телефона бывают сбиты на сутки
  function termOf(r) {
    const until = parseDate(r && r.until);
    if (!until) return { st: 'unknown', until: null, left: null };
    const ended = typeof r.active === 'boolean' ? !r.active : until.getTime() <= Date.now();
    if (ended) return { st: 'expired', until, left: -1 };
    const left = Math.max(0, daysLeft(until));
    return { st: left <= 7 ? 'soon' : 'ok', until, left };
  }
  // Срок по клиентской подписке: left сервер уже посчитал по своим часам, −1 — первые полчаса после конца
  function subTerm(sub) {
    const until = sub && (sub.status === 'active' || sub.status === 'grace') ? parseDate(sub.until) : null;
    if (!until) return { st: 'unknown', until: null, left: null };
    const left = typeof sub.left === 'number' ? sub.left : daysLeft(until);
    if (left < 0) return { st: 'expired', until, left: -1 };
    return { st: left <= 7 ? 'soon' : 'ok', until, left };
  }
  // Подписка клиента (home, renew) одна — с самым дальним сроком, и у владельца двух роутеров она бывает
  // чужой: POST /renew продлит её, а не открытый роутер. Видно это только по сроку — у своей он совпадает
  // с панельным с точностью до полутора суток. У единственного роутера расхождение — правка в панели (К7)
  function otherSub(data, sub) {
    const r = data && data.router;
    if (!r || !Array.isArray(data.routers) || data.routers.length < 2) return false;
    const a = parseDate(r.until);
    const b = sub && (sub.status === 'active' || sub.status === 'grace') ? parseDate(sub.until) : null;
    return !!(a && b && Math.abs(a.getTime() - b.getTime()) >= 36 * 3600000);
  }

  const routerData = () => {
    const rs = views.router && views.router.summary ? views.router.summary() : null;
    return (rs && rs.data) || null;
  };
  const DEAD_ORDER = ['cancelled', 'refunded'];
  const HERE_ORDER = ['delivered', 'activated', 'done'];
  const homeOrders = () => (S.home && Array.isArray(S.home.orders) ? S.home.orders.filter((o) => o && typeof o === 'object') : []);
  // Роутер у человека уже есть: он в сводке или заказ доехал. Пока сводки нет, судим по заказу
  const hasRouter = () => !!((routerData() || {}).router) || homeOrders().some((o) => HERE_ORDER.indexOf(String(o.status)) >= 0);
  // router_available — «роутер или любой заказ», в том числе отменённый (К11). Владелец — тот, у кого
  // роутер, живой заказ или подписка; с одним отменённым заказом человеку нужна витрина, а не «продлить»
  function isOwner() {
    const h = S.home;
    if (!S.auth || !h || !h.router_available) return false;
    if (h.subscription && h.subscription.status) return true;
    return hasRouter() || homeOrders().some((o) => DEAD_ORDER.indexOf(String(o.status)) < 0);
  }
  // Чем продлевать: 'support' | 'sheet' (свой лист) | '' (нечего). Истёкшую подписку ручка продления
  // не берёт («Подписки нет…») — её продлевают через поддержку; туда же — когда у открытого роутера срок
  // кончился, а подписка клиента — другого роутера. Кнопка так и подписана (router.js решает так же)
  function renewWay() {
    const h = S.home;
    if (!isOwner() || !h.has_client) return '';
    const sub = h.subscription || {};
    const rd = routerData();
    const r = rd && rd.router;
    if (sub.status) {
      return r && supportLink() && termOf(r).st === 'expired' && otherSub(rd, sub) ? 'support' : 'sheet';
    }
    if (!hasRouter()) return '';
    return supportLink() ? 'support' : 'sheet';
  }
  const renewBySupport = () => renewWay() === 'support';
  const supportHandle = () => {
    if (!S.auth) return C.support ? '@' + C.support : '';
    const s = S.home && typeof S.home.support === 'string' ? S.home.support : '';
    return /^@\w{3,64}$/.test(s) ? s : '';
  };

  /* ───────────── Спектр ───────────── */

  // Цвет точки спектра (0…1) по тем же опорам, что и --spectrum в tokens.css
  const SPEC_VARS = ['--cyan', '--blue', '--violet', '--magenta'];
  const SPEC_FALLBACK = ['#00D6FC', '#1F6BFF', '#7B4DFF', '#B63CFF'];
  const SPEC_POS = [0, 0.42, 0.72, 1];
  let specStops = null;
  const hexToRgb = (h) => {
    const m = /^#?([0-9a-f]{6})$/i.exec(String(h || '').trim());
    if (!m) return null;
    const n = parseInt(m[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  };
  function specAt(t) {
    if (!specStops) {
      const cs = getComputedStyle(document.documentElement);
      specStops = SPEC_VARS.map((v, i) => hexToRgb(cs.getPropertyValue(v)) || hexToRgb(SPEC_FALLBACK[i]));
    }
    const x = Math.min(1, Math.max(0, t));
    let i = 0;
    while (i < SPEC_POS.length - 2 && x > SPEC_POS[i + 1]) i++;
    const k = (x - SPEC_POS[i]) / (SPEC_POS[i + 1] - SPEC_POS[i]);
    const a = specStops[i], b = specStops[i + 1];
    return '#' + [0, 1, 2].map((j) => Math.round(a[j] + (b[j] - a[j]) * k).toString(16).padStart(2, '0')).join('');
  }

  /* ───────────── Технические значения в тексте → моно-чипы ───────────── */

  const RF = C.router || {};
  const TECH = Array.from(new Set([
    RF.macPage, RF.panelIp, RF.panelHost, RF.wifi24, RF.wifi5, RF.wifiPassword, RF.panelLogin, RF.panelPassword,
    'WAN', 'LAN', 'DHCP', 'PPPoE'
  ].filter(Boolean))).sort((a, b) => b.length - a.length);
  const reEsc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  // Без lookbehind: старые iOS его не понимают, и весь скрипт упал бы с ошибкой
  const TECH_RE = new RegExp('(^|[\\s(«—,])(' + TECH.map((s) => reEsc(esc(s))).join('|') + ')(?=$|[\\s).,:;!?»—])', 'g');
  // После чипа «или» не клеим к следующему слову в «ёлочках»: связка становилась длинным неразрывным куском
  const rich = (text) => tx(text)
    .replace(TECH_RE, '$1<span class="mono">$2</span>')
    .replace(/(<\/span>\s)или (?=«)/g, '$1или\u00a0');

  /* ───────────── Кусочки разметки ───────────── */

  // Ссылка-кнопка в Telegram. Адрес — только после safeUrl: без него кнопки нет вовсе.
  const tgButton = (url, label, cls = 'btn btn-primary') => (safeUrl(url)
    ? `<a class="${cls}" href="${esc(safeUrl(url))}" target="_blank" rel="noopener" data-impact>${ic('plane')}<span>${esc(label)}</span></a>`
    : '');

  // Строка-ссылка с плиткой-иконкой. href — после safeUrl, либо действие (data-action) без адреса.
  function linkRow(target, icon, title, text) {
    const inner = `<span class="support-ic">${ic(icon)}</span>
      <span class="support-body"><b>${tx(title)}</b><span>${tx(text)}</span></span>
      ${ic('chev-right', 'support-chev')}`;
    if (target && target.action) return `<button type="button" class="support-row" data-action="${esc(target.action)}" data-impact>${inner}</button>`;
    const url = safeUrl(target);
    return url ? `<a class="support-row" href="${esc(url)}" target="_blank" rel="noopener" data-impact>${inner}</a>` : '';
  }
  const supportRow = (title, text) => linkRow(supportLink(), 'chat', title, text);

  const kvRow = (key, valueHtml, copyValue, what) => `
    <div class="kv-row">
      <span class="kv-k">${esc(key)}</span>
      <span class="kv-v">${valueHtml}</span>
      ${copyValue ? `<button type="button" class="copy" data-copy="${esc(copyValue)}" aria-label="Скопировать: ${esc(what || key)}">${ic('copy')}</button>` : ''}
    </div>`;

  const accItem = (id, lead, title, html) => `
    <div class="acc">
      <button type="button" class="acc-btn" id="${id}-b" aria-expanded="false" aria-controls="${id}-p" data-acc>
        ${lead}<span class="acc-title">${tx(title)}</span>${ic('chev-down', 'acc-chev')}
      </button>
      <div class="acc-body" id="${id}-p" role="region" aria-labelledby="${id}-b">
        <div class="acc-inner"><p class="qa-text">${html}</p></div>
      </div>
    </div>`;

  // Список на волосяных линиях: голая иконка + заголовок + текст («Почему Titan», «Памятка»)
  const rows = (items, fmt) => `
    <ul class="rows">
      ${items.map((v) => `
        <li class="row">
          ${ic(v.icon, 'row-ic')}
          <div class="row-body"><h3>${tx(v.title)}</h3><p>${fmt(v.text)}</p></div>
        </li>`).join('')}
    </ul>`;

  const secHead = (id, title, lead) => `
    <div class="sec-head">
      <h2 class="sec-title" id="${id}">${tx(title)}</h2>
      ${lead ? `<p class="sec-lead">${tx(lead)}</p>` : ''}
    </div>`;

  // Карточка «не получилось»: текст ошибки уже человеческий, код запроса — мелко, для поддержки
  const failCard = (err, retryAttr, title = 'Не получилось загрузить') => `
    <div class="note-card note-card--quiet" role="alert">
      <span class="note-ic">${ic('alert')}</span>
      <div class="note-body">
        <b>${tx(title)}</b>
        <p>${tx(err && err.message ? err.message : 'Попробуйте ещё раз.')}</p>
        ${err && err.requestId ? `<p class="note-code">Код для поддержки: ${mono(err.requestId)}</p>` : ''}
        ${retryAttr ? `<button type="button" class="btn btn-ghost btn-sm note-btn" ${retryAttr}>${ic('refresh')}<span>Ещё раз</span></button>` : ''}
      </div>
    </div>`;

  const skel = (cls = '') => `<span class="skel ${cls}" aria-hidden="true"></span>`;
  const spinner = () => '<span class="spin" aria-hidden="true"></span>';

  /* ───────────── Силуэты роутеров ───────────── */

  // Ряд светодиодов: размытая подложка + чёткая точка, цвета — по спектру.
  // Номер в --i нужен герою роутера: огни зажигаются по очереди.
  function leds(cx, y, count, gap) {
    let s = '';
    for (let i = 0; i < count; i++) {
      const x = cx + (i - (count - 1) / 2) * gap;
      const c = specAt(count === 1 ? 0 : i / (count - 1));
      s += `<g class="rt-led" style="--i:${i}"><circle class="rt-led-glow" cx="${x}" cy="${y}" r="3.6" fill="${c}" filter="url(#f-glow)"/><circle class="rt-led-core" cx="${x}" cy="${y}" r="2.2" fill="${c}"/></g>`;
    }
    return s;
  }
  // Антенна поворачивается вокруг нижней точки, чтобы «расходиться» веером
  const antenna = (x, top, bottom, angle) =>
    `<rect class="rt-ant" x="${x - 4}" y="${top}" width="8" height="${bottom - top}" rx="4" transform="rotate(${angle} ${x} ${bottom})"/>`;

  // viewBox — чтобы показать силуэт крупно в тесном месте (центр орбиты), без пустых полей вокруг
  function routerArt(shape, viewBox = '0 0 280 150') {
    let body;
    let floor = 84;
    if (shape === 'compact') {
      floor = 64;
      body = antenna(110, 62, 88, -12) + antenna(170, 62, 88, 12) +
        '<rect class="rt-body" x="94" y="84" width="92" height="36" rx="12"/>' +
        '<path class="rt-edge" d="M106 89.5h68"/>' +
        leds(140, 104, 4, 12);
    } else if (shape === 'tower') {
      // Вертикальный корпус; антенны выходят сверху из-за него, поэтому рисуются первыми
      floor = 70;
      body = antenna(113, 12, 40, -16) + antenna(132, 6, 40, -5) + antenna(148, 6, 40, 5) + antenna(167, 12, 40, 16) +
        '<rect class="rt-body" x="104" y="30" width="72" height="92" rx="16"/>' +
        '<path class="rt-edge" d="M118 35.5h44"/>' +
        '<path class="rt-port" d="M124 56h32M124 64h32M124 72h32"/>' +
        leds(140, 108, 4, 12);
    } else {
      floor = 126;
      body = antenna(62, 22, 86, -9) + antenna(107, 16, 80, -3) + antenna(173, 16, 80, 3) + antenna(218, 22, 86, 9) +
        '<rect class="rt-body" x="34" y="78" width="212" height="44" rx="14"/>' +
        '<path class="rt-edge" d="M50 83.5h180"/>' +
        leds(140, 101, 6, 13);
    }
    return `<svg viewBox="${viewBox}" aria-hidden="true" focusable="false">
      <ellipse class="rt-floor" cx="140" cy="131" rx="${floor}" ry="9"/>${body}</svg>`;
  }

  // Силуэт по названию модели: таблица в content.js, чтобы оператор мог поправить без программиста
  function shapeFor(title) {
    const t = String(title || '').toLowerCase();
    const hit = (C.shapes || []).find(([needle]) => needle && t.indexOf(String(needle).toLowerCase()) >= 0);
    return hit ? hit[1] : (C.shapeDefault || 'tower');
  }

  // Задняя панель с подсвеченным WAN
  function portsArt() {
    const lan = [124, 168, 212].map((x) => `<rect class="pt-port" x="${x}" y="66" width="36" height="26" rx="4"/><path class="rt-port" d="M${x + 8} 84h20"/>`).join('');
    const lanLabels = [142, 186, 230].map((x) => `<text class="pt-label" x="${x}" y="120" text-anchor="middle">LAN</text>`).join('');
    return `<svg viewBox="0 0 320 128" role="img" aria-label="Задняя панель роутера: кабель провайдера вставляется в порт WAN">
      <path class="pt-cable" d="M92 2v28"/>
      <rect class="pt-cable-cap" x="83" y="29" width="18" height="13" rx="3"/>
      <!-- стрелка целиком над корпусом (он начинается с y=56), иначе корпус срезает ей низ -->
      <path class="pt-arrow" d="M87 45.5l5 5 5-5"/>
      <text class="pt-note" x="108" y="20">кабель провайдера</text>
      <rect class="pt-body" x="8" y="56" width="304" height="46" rx="12"/>
      <circle class="pt-port" cx="40" cy="79" r="9"/><circle class="pt-port" cx="40" cy="79" r="3"/>
      <rect class="pt-glow" x="72" y="66" width="40" height="26" rx="4" filter="url(#f-glow)"/>
      <rect class="pt-wan" x="72" y="66" width="40" height="26" rx="4"/><path class="pt-wan-pin" d="M81 84h22"/>
      ${lan}
      <circle class="pt-port" cx="282" cy="79" r="3.5"/>
      <text class="pt-label" x="40" y="120" text-anchor="middle">DC</text>
      <text class="pt-label pt-label--wan" x="92" y="120" text-anchor="middle">WAN</text>
      ${lanLabels}
    </svg>`;
  }

  /* ───────────── Орбита устройств ───────────── */

  const ORBIT_SEC = 8; // один оборот точки-сигнала, должен совпадать с --T
  const DEVICE_ICONS = [
    [/телев|tv/i, 'tv'], [/пристав|консол/i, 'gamepad'], [/ноутб|компьют/i, 'laptop'],
    [/планш/i, 'tablet'], [/телеф|смартф/i, 'phone'], [/колонк/i, 'speaker'], [/гост/i, 'users']
  ];
  const deviceIcon = (name) => (DEVICE_ICONS.find(([re]) => re.test(name)) || [null, 'wifi'])[1];
  const fromTop = (a) => (((a + 90) % 360) + 360) % 360; // угол по часовой от «12 часов»

  // Раскладка по кольцу: при нечётном числе одно устройство сверху, остальные — зеркальными
  // парами, внизу зазор. Длинные подписи — туда, где больше места (считаем по самому узкому
  // экрану 360px: радиус кольца 108px, орбита во всю ширину героя — от центра до рамки ≈163px).
  function orbitSlots(devices) {
    const n = devices.length;
    const odd = n % 2 === 1;
    const pairs = Math.floor(n / 2);
    const R0 = 108, HALF = 163;
    const groups = [];
    if (odd) groups.push({ angles: [-90], room: HALF });
    for (let k = 1; k <= pairs; k++) {
      // Верхняя пара не выше −36°: иначе на 360px её подписи почти касаются верхней (зазор ~3px)
      const a = odd
        ? (pairs === 1 ? 56 : -36 + ((k - 1) * 92) / (pairs - 1))
        : (pairs === 1 ? 0 : -60 + ((k - 1) * 120) / (pairs - 1));
      const dx = Math.abs(Math.cos((a * Math.PI) / 180)) * R0;
      // сбоку мешает край экрана, сверху и снизу — соседка по паре на той же высоте
      groups.push({ angles: [a, 180 - a], room: Math.min(HALF - dx, dx) });
    }
    groups.sort((g1, g2) => g2.room - g1.room);
    const labels = devices.slice().sort((a, b) => b.length - a.length);
    const out = [];
    let li = 0;
    groups.forEach((g) => g.angles.forEach((a) => { if (li < labels.length) out.push({ a, label: labels[li++] }); }));
    out.sort((p, q) => fromTop(p.a) - fromTop(q.a));
    return out.map((p, i) => {
      const rad = (p.a * Math.PI) / 180;
      return {
        label: p.label,
        x: Math.cos(rad).toFixed(4),
        y: Math.sin(rad).toFixed(4),
        // вспышка подписи — в момент, когда точка проходит над ней
        delay: ((fromTop(p.a) / 360) * ORBIT_SEC).toFixed(2),
        color: specAt(out.length > 1 ? i / (out.length - 1) : 0)
      };
    });
  }

  function orbit(devices) {
    if (!devices.length) return '';
    const chips = orbitSlots(devices).map((s) =>
      `<span class="orbit-chip" style="--x:${s.x};--y:${s.y};--d:${s.delay}s;--c:${s.color}">${ic(deviceIcon(s.label))}<span>${esc(s.label)}</span></span>`
    ).join('');
    const said = 'К роутеру подключаются: ' + devices.map((d) => String(d).toLowerCase()).join(', ');
    return `
      <div class="orbit" style="--T:${ORBIT_SEC}s" role="img" aria-label="${esc(said)}">
        <div class="orbit-ring"></div>
        <div class="orbit-ring orbit-ring--inner"></div>
        <div class="orbit-pulse"></div>
        <div class="orbit-pulse orbit-pulse--late"></div>
        <div class="orbit-spin"></div>
        <i class="orbit-dot"></i>
        <div class="orbit-core">${routerArt('tower', '78 0 124 142')}</div>
        ${chips}
      </div>`;
  }

  /* ───────────── Витрина: данные ───────────── */

  function normProduct(p) {
    let specs = [];
    if (Array.isArray(p.specs)) specs = p.specs.filter((a) => Array.isArray(a) && a.length >= 2);
    else if (p.specs && typeof p.specs === 'object') specs = Object.keys(p.specs).map((k) => [k, p.specs[k]]);
    return {
      id: String(p.id == null ? p.slug || '' : p.id),
      title: String(p.title || ''),
      tagline: String(p.subtitle || ''),
      price: toNum(p.price),
      oldPrice: toNum(p.old_price),
      inStock: p.in_stock !== false,
      preorder: !!p.preorder,
      specs,
      photo: safeImg(p.photo_url),
      buyUrl: safeUrl(p.buy_url) || (!S.auth && C.bot ? 'https://t.me/' + encodeURIComponent(C.bot) : ''),
      shape: p.shape || shapeFor(p.title)
    };
  }
  function normPlan(p) {
    const months = Number(p.months) || parseInt(String(p.period || ''), 10) || 1;
    return {
      id: String(p.id),
      title: String(p.title || ''),
      months,
      extra: Number(p.extra_days) || 0,
      price: toNum(p.price),
      oldPrice: toNum(p.old_price),
      perMonth: toNum(p.price_per_month != null ? p.price_per_month : p.per_month),
      isDefault: !!p.is_default,
      desc: String(p.description || '')
    };
  }

  async function loadShop() {
    if (!S.auth) {
      S.shop = {
        products: (C.products || []).map(normProduct),
        plans: (C.plans || []).map(normPlan),
        faq: C.faq || [],
        example: true
      };
      pickDefaultPlan();
      return;
    }
    S.shop = null;
    S.shopErr = null;
    renderShop();
    // Сроки берём из /plans (сырые цены — для итога «роутер + подписка»), модели и вопросы — из /pitch
    const [pitch, plans] = await Promise.allSettled([API.request('/pitch'), API.request('/plans')]);
    if (pitch.status === 'rejected') {
      S.shopErr = pitch.reason;
      renderShop();
      return;
    }
    const pd = pitch.value || {};
    let planList = plans.status === 'fulfilled' && Array.isArray(plans.value.plans) ? plans.value.plans : [];
    if (!planList.length && Array.isArray(pd.plans)) planList = pd.plans;
    S.shop = {
      products: (Array.isArray(pd.products) ? pd.products : []).map(normProduct),
      plans: planList.map(normPlan).filter((p) => Number.isFinite(p.price)),
      faq: (Array.isArray(pd.faq) ? pd.faq : []).filter((f) => f && f.question && f.answer),
      example: false
    };
    pickDefaultPlan();
    renderShop();
  }

  function pickDefaultPlan() {
    const plans = S.shop ? S.shop.plans : [];
    if (plans.find((p) => p.id === S.plan)) return;
    S.plan = (plans.find((p) => p.isDefault) || plans[plans.length - 1] || {}).id || null;
  }
  const currentPlan = () => (S.shop && (S.shop.plans.find((p) => p.id === S.plan) || S.shop.plans[0])) || null;

  /* ───────────── Главная ───────────── */

  const minOf = (xs) => { const v = xs.filter((n) => Number.isFinite(n) && n > 0); return v.length ? Math.min.apply(null, v) : 0; };

  function heroPrice() {
    if (!S.shop) return '';
    const r = minOf(S.shop.products.map((p) => p.price));
    const p = minOf(S.shop.plans.map((x) => x.price));
    if (!r) return '';
    return `${typo('Роутер с подпиской — от')} <b>${esc(money(r + p))}</b>`;
  }

  function viewHome() {
    const buy = C.buySteps || [];
    const last = Math.max(1, buy.length - 1);
    const owner = isOwner();
    const way = renewWay();
    return `
      <div id="home-mine" class="home-mine"></div>
      <div class="hero">
        <p class="eyebrow hero-eyebrow">Приезжает уже настроенным</p>
        ${orbit(C.devices || [])}
        <h1 class="hero-title">Роутер, с&nbsp;которым всё <span class="spec">открывается</span></h1>
        <p class="hero-lead">${typo('Игровые платформы, нейросети и стриминги — на телевизоре, приставке и телефонах. Ничего не нужно ставить.')}</p>
        ${owner ? '' : `<p class="hero-price" id="hero-price">${heroPrice()}</p>`}
        <div class="hero-actions">
          ${owner ? '' : `<a class="btn btn-primary" href="#models" data-impact><span>Выбрать роутер</span>${ic('arrow-right')}</a>`}
          <a class="btn btn-ghost" href="#setup" data-impact>${owner ? 'Как подключить роутер' : 'Я уже купил — как подключить'}</a>
        </div>
      </div>

      <section class="sec" aria-labelledby="h-why">
        ${secHead('h-why', 'Почему Titan')}
        ${rows(C.value || [], tx)}
      </section>

      <section class="sec" aria-labelledby="h-how">
        ${secHead('h-how', 'Как это работает')}
        <ol class="steps">
          ${buy.map((s, i) => `
            <li class="step" style="--a:${specAt(i / last)};--b:${specAt((i + 1) / last)}">
              <span class="step-n" aria-hidden="true">${i + 1}</span>
              <div class="step-body"><h3>${tx(s.title)}</h3><p>${tx(s.text)}</p></div>
            </li>`).join('')}
        </ol>
      </section>

      <div class="support-rows">
        ${supportRow('Остались вопросы?', 'Ответит живой человек в Telegram')}
        ${way === 'support' ? linkRow(supportLink(), 'clock', 'Подписка закончилась?', 'Продлить через поддержку') : ''}
        ${way === 'sheet' ? linkRow({ action: 'renew' }, 'clock', 'Уже пользуетесь?', 'Продлить подписку') : ''}
        ${!S.auth ? linkRow(botLink('renew'), 'clock', 'Уже пользуетесь?', 'Продлить подписку в боте') : ''}
      </div>`;
  }

  // Карточка «Мой роутер» наверху главной: у кого есть роутер или заказ.
  // Связь, модель и срок — из GET /router, того же роутера, что на вкладке «Роутер»
  function renderMine() {
    const box = $('#home-mine');
    if (!box) return;
    const h = S.home;
    const rs = views.router && views.router.summary ? views.router.summary() : null;
    const rd = rs && rs.data;
    const r = rd && rd.router;
    const orders = h && Array.isArray(h.orders) ? h.orders : [];
    const tabDot = $('.tab[data-tab="router"] .tab-dot');
    if (tabDot) tabDot.hidden = true;
    // Сервер не пустил — не делаем вид, что это новый человек: владелец роутера иначе не поймёт,
    // куда пропала его карточка
    const deny = S.auth && S.homeErr && S.homeErr.status;
    if (deny === 401 || deny === 403 || deny === 404) {
      const [title, text] = deny === 401
        ? ['Вход устарел', 'Закройте и откройте приложение заново — из бота или кнопкой в меню.']
        : deny === 403 ? ['Пока не для всех', S.homeErr.message]
          : ['Приложение сейчас недоступно', 'Мы его настраиваем. Загляните чуть позже — всё, что нужно, пока есть в боте.'];
      box.innerHTML = `<div class="note-card note-card--quiet" role="alert"><span class="note-ic">${ic(deny === 404 ? 'clock' : 'lock')}</span>
        <div class="note-body"><b>${tx(title)}</b><p>${tx(text)}</p></div></div>`;
      return;
    }
    if (!S.auth || !h || (!h.router_available && !orders.length)) { box.innerHTML = ''; return; }

    const sub = h.subscription || {};
    const gone = !!r && (r.status === 'revoked' || r.status === 'blocked');
    // Срок — того роутера, что на карточке (router.until), как на его вкладке. Клиентская подписка —
    // с самым дальним сроком и у владельца двух роутеров бывает чужой (К7): её берём, только пока
    // роутера нет в сводке (заказ едет) или когда панель срок не дала, а роутер у человека один
    let t = { st: 'unknown', until: null, left: null };
    if (!r) t = subTerm(sub);
    else if (!gone && r.activated) {
      t = termOf(r);
      if (t.st === 'unknown' && !(Array.isArray(rd.routers) && rd.routers.length > 1)) t = subTerm(sub);
    }
    const { until, left } = t;
    const expired = t.st === 'expired';
    const soon = t.st === 'soon';

    let art = ic('router'), kicker = 'Мой роутер', title = 'Мой роутер', line = '', dot = '';
    let subLine = '';
    if (r) {
      title = r.model || 'Ваш роутер';
      art = `<span class="mine-art${r.online && !gone ? '' : ' is-off'}">${routerArt(shapeFor(r.model), '20 0 240 142')}</span>`;
      if (gone) { dot = 'off'; line = r.status === 'blocked' ? 'Заблокирован' : 'Отвязан от аккаунта'; }
      else if (r.online) { dot = 'on'; line = r.clients ? `На связи · ${r.clients} ${plural(r.clients, 'устройство', 'устройства', 'устройств')}` : 'На связи'; }
      else { dot = 'off'; line = r.activated ? 'Молчит' : 'Ждём выхода на связь'; }
      if (t.st === 'ok') {
        // Дата и «ещё N дней» не рвутся посередине: на 360px строка переносится только после запятой
        const nb = (x) => x.replace(/ /g, '\u00a0');
        subLine = `Подписка до ${nb(dayMonth(until))}, ${nb(left === 0 ? 'последний день' : `ещё ${left} ${plural(left, 'день', 'дня', 'дней')}`)}`;
      } else if (!gone && !r.activated && sub.status === 'pending') {
        // Ожидающая подписка — про роутер, который ещё не включали; у включённого она была бы чужой
        subLine = 'Подписка начнётся с первого включения';
      }
    } else if (rs && rs.state === 'loading' && !rd) {
      line = 'Загружаем…';
    } else {
      const o = (rd && rd.order) || orders[0];
      if (o) {
        art = ic('box');
        kicker = 'Мой заказ';
        title = o.number ? String(o.number) : 'Заказ';
        line = String(o.status_title || '');
      } else {
        line = 'Откройте, чтобы посмотреть';
      }
    }
    if (tabDot) tabDot.hidden = !(r && r.online && !gone);

    // «Скоро» и «закончилась» — не отдельная плашка под карточкой, а строка срока в ней самой:
    // иначе срок говорился дважды подряд («ещё 2 дня» и «закончится через 2 дня»)
    let term = '';
    if (expired || soon) {
      const nb = (x) => x.replace(/ /g, '\u00a0');
      const text = expired ? '<b>Подписка закончилась</b><span>Зарубежные сервисы не открываются</span>'
        : esc(`Подписка до ${nb(dayMonth(until))}, ${nb(left === 0 ? 'последний день' : `ещё ${left} ${plural(left, 'день', 'дня', 'дней')}`)}`);
      const btn = renewBySupport()
        ? `<a class="mine-term-b" href="${esc(supportLink())}" target="_blank" rel="noopener" data-impact>Написать</a>`
        : '<button type="button" class="mine-term-b" data-action="renew" data-impact>Продлить</button>';
      term = `<div class="mine-term">${ic('clock', 'mine-term-ic')}<span class="mine-term-t">${text}</span>${btn}</div>`;
      subLine = '';
    }

    box.innerHTML = `
      <div class="mine${expired ? ' is-bad' : soon ? ' is-warn' : ''}">
        <a class="mine-main" href="#router" data-impact>
          <span class="mine-ic">${art}</span>
          <span class="mine-body">
            <span class="mine-k">${esc(kicker)}</span>
            <b class="mine-t">${esc(title)}</b>
            <span class="mine-s">${dot ? `<i class="live-dot${dot === 'on' ? ' live-dot--pulse' : ' live-dot--off'}"></i>` : ''}<span>${esc(line)}</span></span>
            ${subLine ? `<span class="mine-sub">${esc(subLine)}</span>` : ''}
          </span>
          ${ic('chev-right', 'mine-chev')}
        </a>
        ${term}
      </div>`;
  }

  async function loadHome() {
    try {
      S.home = await API.request('/home');
      S.homeErr = null;
    } catch (e) {
      S.home = null;
      S.homeErr = e;
    }
    emit('home', S.home);
    renderHomeView();
    renderHelp();
    syncTopSupport();
    if (S.home && S.home.router_available && views.router && views.router.preload) views.router.preload();
  }

  // Владелец ли это и чем продлевать, порой видно только по сводке роутера, а она приходит после /home:
  // тогда перерисовываем главную и «Помощь» целиком, в остальных случаях — одну карточку
  let homeKey = '';
  const homeKeyNow = () => `${isOwner()}|${renewWay()}`;

  function renderHomeView() {
    homeKey = homeKeyNow();
    viewEl.home.innerHTML = viewHome();
    renderMine();
  }

  function onRouter() {
    if (homeKeyNow() === homeKey) { renderMine(); return; }
    renderHomeView();
    renderHelp();
  }

  /* ───────────── Модели ───────────── */

  // Для экранного диктора: «подписка на 12 месяцев 3 490» (на экране срок виден в липком переключателе)
  const planFor = (p) => 'на ' + p.title + ' ';
  const unitOf = (p) => String(p.title || '').replace(/^\s*\d+\s*/, '') || 'мес.';

  function planInfo(p) {
    if (!p) return '';
    const tags = [];
    if (Number.isFinite(p.oldPrice) && p.oldPrice > p.price) {
      tags.push(`<span class="tag tag--spec">Экономия ${Math.round((1 - p.price / p.oldPrice) * 100)}%</span>`);
    }
    if (p.extra > 0) tags.push(`<span class="tag tag--ok">+${p.extra} ${plural(p.extra, 'день', 'дня', 'дней')} в подарок</span>`);
    if (!tags.length) tags.push('<span class="tag tag--plain">Без скидки</span>');
    const per = Number.isFinite(p.perMonth) && p.perMonth > 0 ? p.perMonth : p.price / (p.months || 1);
    return tags.join('') + `<span class="plan-month">${p.months > 1 ? '≈ ' : ''}<b>${esc(money(Math.round(per)))}</b>/мес</span>`;
  }

  // Не рвём строку между числом и единицей и после косой черты («Гбит/с»)
  const keepUnits = (v) => String(v).replace(/(\d) (?=\S)/g, '$1\u00a0').replace(/\/(?=\S)/g, '/\u2060');

  // Порядок карточки — как читает обычный человек: для кого → что это → сколько → купить.
  // Характеристики с жаргоном свёрнуты вниз.
  function productCard(p, i) {
    const plan = currentPlan();
    const hasPrice = Number.isFinite(p.price);
    const total = hasPrice && plan ? p.price + plan.price : p.price;
    const out = !p.inStock && !p.preorder;
    const id = 'p-' + i;
    const specs = p.specs.slice(0, 6);
    const kicker = [];
    if (p.preorder && !p.inStock) kicker.push('<span class="product-badge">Под заказ</span>');
    if (out) kicker.push('<span class="product-off">Нет в наличии</span>');
    // Фото — с тем же свечением, что и силуэт; не загрузилось — подменяем силуэтом (см. bindPhotos)
    const art = p.photo
      ? `<img class="product-photo" src="${esc(p.photo)}" alt="" loading="lazy" decoding="async" data-shape="${esc(p.shape)}">`
      : routerArt(p.shape);
    const label = out ? 'Спросить о поступлении' : (p.preorder && !p.inStock ? 'Оформить предзаказ' : 'Оформить в Telegram');
    return `
      <article class="product" aria-labelledby="${id}">
        <div class="product-art${p.photo ? ' has-photo' : ''}">${art}</div>
        <div class="product-body">
          ${kicker.length ? `<p class="eyebrow product-kicker">${kicker.join('')}</p>` : ''}
          <h2 class="product-name" id="${id}">${esc(p.title)}</h2>
          ${p.tagline ? `<p class="product-tag">${tx(p.tagline)}</p>` : ''}
          ${hasPrice ? `
          <div class="calc">
            <span class="calc-sum"><span class="sr-only">Итого </span><span class="num" data-total data-base="${p.price}" data-v="${total}">${esc(money(total))}</span></span>
            <span class="calc-parts">
              <span>роутер ${Number.isFinite(p.oldPrice) && p.oldPrice > p.price ? `<s class="calc-old">${esc(num(p.oldPrice))}</s> ` : ''}<span class="num">${esc(num(p.price))}</span></span>
              ${plan ? `<span>+ подписка <span class="sr-only" data-plan-sr>${esc(planFor(plan))}</span><span class="num" data-plan-price data-bare data-v="${plan.price}">${esc(num(plan.price))}</span></span>` : ''}
            </span>
          </div>` : ''}
          ${tgButton(p.buyUrl, label, out ? 'btn btn-ghost' : 'btn btn-primary')}
          ${specs.length ? `
          <div class="acc specs-acc">
            <button type="button" class="acc-btn" id="${id}-sb" aria-expanded="false" aria-controls="${id}-sp" data-acc>
              <span class="acc-title">Характеристики</span>${ic('chev-down', 'acc-chev')}
            </button>
            <div class="acc-body" id="${id}-sp" role="region" aria-labelledby="${id}-sb">
              <div class="acc-inner">
                <dl class="specs">
                  ${specs.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(keepUnits(v))}</dd></div>`).join('')}
                </dl>
              </div>
            </div>
          </div>` : ''}
        </div>
      </article>`;
  }

  function modelsSkeleton() {
    return `
      <div class="seg seg--skel" aria-hidden="true">${skel('skel-seg')}</div>
      <div class="products" aria-busy="true">
        ${[0, 1].map(() => `
          <div class="product product--skel" aria-hidden="true">
            <div class="product-art"></div>
            <div class="product-body">${skel('skel-line w40')}${skel('skel-title')}${skel('skel-line w80')}${skel('skel-btn')}</div>
          </div>`).join('')}
      </div>`;
  }

  function viewModels() {
    const head = `
      <header class="page-head">
        <h1 class="page-title">Модели</h1>
        <p class="page-lead">${typo('Каждый роутер приезжает настроенным. В цену сразу входит подписка на выбранный срок.')}</p>
      </header>`;
    if (S.shopErr) return head + failCard(S.shopErr, 'data-retry="shop"', 'Не получилось загрузить цены');
    if (!S.shop) return head + modelsSkeleton();
    const plans = S.shop.plans;
    const idx = Math.max(0, plans.findIndex((p) => p.id === S.plan));
    const example = S.shop.example ? `<p class="example-note">${ic('info')}<span>${typo('Пример цен — откройте в Telegram, чтобы увидеть актуальные.')}</span></p>` : '';
    const products = S.shop.products;
    return `${head}${example}
      <section class="catalog" aria-labelledby="plan-label">
        ${plans.length ? `
        <span class="eyebrow plan-label" id="plan-label">Срок подписки</span>
        <!-- Липкий выбор срока: он должен оставаться рядом с любой карточкой. Поэтому обёртка —
             прямой ребёнок секции, где лежат и карточки: sticky держится только в пределах родителя. -->
        <div class="plan-sticky">
          <div class="seg" role="radiogroup" aria-labelledby="plan-label" style="--n:${plans.length};--i:${idx}">
            <span class="seg-ind" aria-hidden="true"></span>
            ${plans.map((p) => {
              const on = p.id === S.plan;
              return `<button type="button" class="seg-btn" role="radio" aria-checked="${on}" tabindex="${on ? 0 : -1}" data-plan="${esc(p.id)}" aria-label="${esc(p.title)}${p.isDefault ? ', рекомендуем' : ''}"><b>${esc(p.months)}</b><span>${esc(unitOf(p))}</span>${p.isDefault ? '<i class="seg-best" aria-hidden="true"></i>' : ''}</button>`;
            }).join('')}
          </div>
        </div>
        <div class="plan-info" id="plan-info" aria-live="polite">${planInfo(currentPlan())}</div>
        <p class="plan-note">${ic('clock')}<span>${typo('Подписка начнётся, когда роутер впервые подключится к интернету у вас дома.')}</span></p>` : ''}

        <div class="products">${products.length ? products.map(productCard).join('') : `<p class="empty-line">${typo('Сейчас моделей в продаже нет. Напишите в поддержку — подскажем, когда появятся.')}</p>`}</div>
      </section>

      ${supportRow('Не знаете, какой выбрать?', 'Подскажем в Telegram')}`;
  }

  // Фото товара не загрузилось (адрес устарел, сеть) — ставим фирменный силуэт, а не пустой квадрат
  function bindPhotos(root) {
    $$('img.product-photo', root).forEach((img) => {
      const fallback = () => {
        const art = img.parentNode;
        if (!art) return;
        art.classList.remove('has-photo');
        art.innerHTML = routerArt(img.dataset.shape || 'tower');
      };
      if (img.complete && !img.naturalWidth) fallback();
      else img.addEventListener('error', fallback, { once: true });
    });
  }

  function renderShop() {
    viewEl.models.innerHTML = viewModels();
    bindPhotos(viewEl.models);
    const price = $('#hero-price');
    if (price) price.innerHTML = heroPrice();
    renderHelp();
  }

  /* ───────────── Подключение (шаги) ───────────── */

  const steps = C.setup || [];
  const types = C.connectionTypes || [];
  const RING_C = 2 * Math.PI * 27; // длина окружности кольца прогресса

  // Отметки шагов храним по заголовку: если оператор поменяет порядок шагов, отметки не съедут
  const DONE_KEY = 'titan.setup.done';
  const done = new Set((store.get(DONE_KEY, []) || []).filter((t) => typeof t === 'string'));
  const isDone = (s) => done.has(s.title);
  const doneCount = () => steps.filter(isDone).length;

  // Типы подключения — свёрнуты внутри шага 4: нужны только тем, у кого заводской тип не подошёл
  function ctypesBlock() {
    const ct = types.find((t) => t.id === S.ctype) || types[0];
    return `
      <div class="acc sub-acc">
        <button type="button" class="acc-btn" id="wan-b" aria-expanded="false" aria-controls="wan-p" data-acc>
          <span class="acc-title">${tx('У меня не ' + types[0].title)}</span>${ic('chev-down', 'acc-chev')}
        </button>
        <div class="acc-body" id="wan-p" role="region" aria-labelledby="wan-b">
          <div class="acc-inner"><div class="sub-pad">
            <div class="ctypes" role="tablist" aria-label="Тип подключения">
              ${types.map((t) => {
                const on = t.id === ct.id;
                return `<button type="button" class="ctype" role="tab" id="ct-${esc(t.id)}" aria-selected="${on}" aria-controls="ct-panel" tabindex="${on ? 0 : -1}" data-ctype="${esc(t.id)}"><b>${esc(t.title)}</b><span>${esc(t.sub)}</span></button>`;
              }).join('')}
            </div>
            <div class="ctype-panel" id="ct-panel" role="tabpanel" aria-labelledby="ct-${esc(ct.id)}">${rich(ct.text)}</div>
            <p class="wan-note">${ic('info')}<span>При любом типе кабель&nbsp;— в&nbsp;порт ${mono('WAN')}.</span></p>
          </div></div>
        </div>
      </div>`;
  }

  function helper(kind) {
    switch (kind) {
      case 'ports':
        return `<div class="helper ports">${portsArt()}
          <p class="ports-cap">Порт ${mono('WAN')} обычно выделен цветом. Остальные&nbsp;— ${mono('LAN')}.</p></div>`;
      case 'wifi': {
        const nets = [RF.wifi24, RF.wifi5].filter(Boolean).map(mono).join('<span class="kv-sep">или</span>');
        return `<div class="helper">
          <div class="kv kv--short">
            ${kvRow('Сеть', nets)}
            ${kvRow('Пароль', mono(RF.wifiPassword), RF.wifiPassword, 'пароль Wi‑Fi')}
          </div>
        </div>`;
      }
      case 'panel':
        return `<div class="helper">
          <div class="kv">
            ${kvRow('Адрес', mono(RF.panelIp), RF.panelIp, 'адрес панели')}
            ${RF.panelHost ? kvRow('Или', mono(RF.panelHost), RF.panelHost, 'адрес ' + RF.panelHost) : ''}
            ${kvRow('Логин, пароль', `${mono(RF.panelLogin)}<span class="kv-sep">/</span>${mono(RF.panelPassword)}`)}
          </div>
          <a class="btn btn-ghost btn-sm helper-btn" href="${esc(safeUrl(RF.panelUrl))}" target="_blank" rel="noopener" data-local data-impact>${ic('external')}<span>Открыть панель</span></a>
          <p class="hint">${ic('info')}<span>${typo('Только из домашней сети: телефон или компьютер должен быть подключён к Wi‑Fi роутера.')}</span></p>
        </div>`;
      case 'wan':
        return types.length ? `<div class="helper">${ctypesBlock()}</div>` : '';
      case 'done':
        // Это картинка-пример, а не живой статус: подпись над ней, рамка окна, точка без пульса
        return `<div class="helper">
          <p class="mock-cap">Так выглядит в панели роутера:</p>
          <div class="mock" role="img" aria-label="Пример из панели роутера: блок «Сервер и доступ», зелёный индикатор и надпись «Работает»">
            <div class="mock-bar" aria-hidden="true"><i></i><i></i><i></i></div>
            <div class="status" aria-hidden="true"><span class="status-k">Сервер и доступ</span><span class="status-v"><i class="live-dot live-dot--static"></i>Работает</span></div>
          </div>
        </div>`;
      default:
        return '';
    }
  }

  // В этих шагах все значения уже есть в табличке под текстом с кнопкой копирования —
  // в самом тексте их чипами не выделяем, чтобы не показывать одно и то же дважды
  const PLAIN_KINDS = ['wifi', 'panel'];

  function stepCard(s, i, open) {
    const isOn = isDone(s);
    const id = 'st-' + i;
    const last = i === steps.length - 1;
    return `
      <li class="scard acc${open ? ' is-open' : ''}${isOn ? ' is-done' : ''}" data-step="${i}">
        <button type="button" class="acc-btn" id="${id}-b" aria-expanded="${open}" aria-controls="${id}-p" data-acc>
          <span class="snum" aria-hidden="true">${i + 1}${ic('check')}</span>
          <span class="acc-title">${tx(s.title)}<span class="sr-only" data-done-sr>${isOn ? ' — сделано' : ''}</span></span>
          ${ic('chev-down', 'acc-chev')}
        </button>
        <div class="acc-body" id="${id}-p" role="region" aria-labelledby="${id}-b">
          <div class="acc-inner"><div class="scard-pad">
            <p class="scard-text">${(PLAIN_KINDS.indexOf(s.kind) >= 0 ? tx : rich)(s.text)}</p>
            ${helper(s.kind)}
            <button type="button" class="done-btn" role="checkbox" aria-checked="${isOn}" data-check="${i}">
              <span class="done-box">${ic('check')}</span>
              <span class="done-label done-label--todo">${last ? 'Готово' : `Готово — к&nbsp;шагу ${i + 2}`}</span>
              <span class="done-label done-label--done">Сделано</span>
              ${last ? '' : ic('chev-right', 'done-chev')}
            </button>
          </div></div>
        </div>
      </li>`;
  }

  function progressInner() {
    const n = steps.length, d = doneCount(), all = n > 0 && d === n;
    const next = steps.find((s) => !isDone(s));
    const offset = RING_C * (1 - (n ? d / n : 0));
    return `
      <div class="ring">
        <svg viewBox="0 0 64 64" aria-hidden="true">
          <circle class="ring-track" cx="32" cy="32" r="27"/>
          <circle class="ring-val" cx="32" cy="32" r="27" style="stroke-dasharray:${RING_C.toFixed(2)} ${(RING_C + 2).toFixed(2)};stroke-dashoffset:${offset.toFixed(2)}"/>
        </svg>
        <span class="ring-n">${all ? ic('check') : `${d}/${n}`}</span>
      </div>
      <div class="progress-text">
        <b>${all ? 'Всё подключено' : `Готово ${d} из ${n}`}</b>
        <span>${typo(all ? 'Роутер работает — можно пользоваться.' : `Дальше: ${esc(next ? next.title : '')}`)}</span>
      </div>
      <button type="button" class="progress-reset" data-reset-steps aria-label="Сбросить отметки"${d ? '' : ' hidden'}>${ic('refresh')}</button>`;
  }

  // Пошаговое подключение — одно на всё приложение: вкладка «Роутер» показывает его в разных местах
  // (подэкран «Инструкция», ожидание связи, вне Telegram). Одновременно в разметке оно одно.
  function guideHTML(opts = {}) {
    const firstOpen = opts.collapsed ? -1 : steps.findIndex((s) => !isDone(s));
    return `
      <div class="guide">
        <section class="progress" aria-live="polite" aria-label="Прогресс подключения">${progressInner()}</section>
        <ol class="setup-list">${steps.map((s, i) => stepCard(s, i, i === firstOpen)).join('')}</ol>
        ${opts.trouble === false ? '' : `
        <section class="sec" aria-labelledby="h-trouble">
          ${secHead('h-trouble', 'Если не работает', 'Сначала — самые частые случаи.')}
          <div class="qa qa--icons">
            ${(C.trouble || []).map((t, i) => accItem('tr-' + i, `<span class="step-n qa-n" aria-hidden="true">${i + 1}</span>`, t.title, rich(t.text))).join('')}
          </div>
        </section>`}
        ${opts.support === false ? '' : supportRow('Не получается?', 'Напишите — разберёмся вместе')}
      </div>`;
  }
  const guideRoot = () => $('.guide', viewEl.router) || $('.guide');
  const cardEl = (i) => { const g = guideRoot(); return g ? $(`.scard[data-step="${i}"]`, g) : null; };

  function setAcc(item, open) {
    if (!item) return;
    item.classList.toggle('is-open', open);
    const btn = item.querySelector('.acc-btn');
    if (btn) btn.setAttribute('aria-expanded', String(open));
  }

  function updateStepCard(i) {
    const card = cardEl(i);
    if (!card) return;
    const isOn = isDone(steps[i]);
    card.classList.toggle('is-done', isOn);
    $('.done-btn', card).setAttribute('aria-checked', String(isOn));
    $('[data-done-sr]', card).textContent = isOn ? ' — сделано' : '';
  }

  function updateProgress() {
    const g = guideRoot();
    const wrap = g && $('.progress', g);
    if (!wrap) return;
    const n = steps.length, d = doneCount(), all = n > 0 && d === n;
    const next = steps.find((s) => !isDone(s));
    // Кольцо меняем на месте, чтобы сработал переход по stroke-dashoffset
    $('.ring-val', wrap).style.strokeDashoffset = (RING_C * (1 - (n ? d / n : 0))).toFixed(2);
    $('.ring-n', wrap).innerHTML = all ? ic('check') : `${d}/${n}`;
    $('.progress-text b', wrap).textContent = all ? 'Всё подключено' : `Готово ${d} из ${n}`;
    $('.progress-text span', wrap).textContent = typo(all ? 'Роутер работает — можно пользоваться.' : `Дальше: ${next ? next.title : ''}`);
    $('[data-reset-steps]', wrap).hidden = d === 0;
  }

  function saveDone() { store.set(DONE_KEY, Array.from(done)); }

  const smooth = () => (reducedMotion() ? 'auto' : 'smooth');

  function toggleStep(i, btn) {
    const s = steps[i];
    if (!s) return;
    const isOn = !isDone(s);
    if (isOn) done.add(s.title); else done.delete(s.title);
    saveDone();
    updateStepCard(i);
    updateProgress();
    if (!isOn) { haptic('select'); return; }
    haptic('success');
    // Отметили — сворачиваем шаг и открываем следующий несделанный
    const card = cardEl(i);
    setAcc(card, false);
    let next = steps.findIndex((st, j) => j > i && !isDone(st));
    if (next < 0) next = steps.findIndex((st) => !isDone(st));
    const g = guideRoot();
    const target = next >= 0 ? cardEl(next) : g && $('.progress', g);
    if (next >= 0) setAcc(target, true);
    if (btn && document.activeElement === btn) {
      const f = next >= 0 ? $('.acc-btn', target) : $('.acc-btn', card);
      if (f) f.focus({ preventScroll: true });
    }
    // ждём, пока свернётся текущий шаг, иначе прокрутка промахнётся
    if (target) setTimeout(() => target.scrollIntoView({ behavior: smooth(), block: 'start' }), 320);
  }

  function resetSteps() {
    done.clear();
    saveDone();
    steps.forEach((_, i) => { updateStepCard(i); setAcc(cardEl(i), i === 0); });
    updateProgress();
    haptic('impact');
    const g = guideRoot();
    if (g) $('.progress', g).scrollIntoView({ behavior: smooth(), block: 'start' });
  }

  function setCtype(id, btn) {
    if (id === S.ctype) return;
    const t = types.find((x) => x.id === id);
    if (!t) return;
    S.ctype = id;
    haptic('select');
    const root = btn.closest('.guide') || document;
    $$('.ctype', root).forEach((b) => {
      const isOn = b.dataset.ctype === id;
      b.setAttribute('aria-selected', String(isOn));
      b.tabIndex = isOn ? 0 : -1;
    });
    const panel = $('#ct-panel', root);
    panel.innerHTML = rich(t.text);
    panel.setAttribute('aria-labelledby', 'ct-' + id);
    restartAnim(panel, 'is-swap');
  }

  /* ───────────── Помощь ───────────── */

  function viewHelp() {
    const nets = [RF.wifi24, RF.wifi5].filter(Boolean).map(mono).join('');
    const faq = S.shop ? S.shop.faq : [];
    const sup = supportLink();
    const handle = supportHandle();
    const way = renewWay();
    const renewBtn = way === 'support' ? tgButton(sup, 'Продлить через поддержку', 'btn btn-ghost')
      : way === 'sheet' ? `<button type="button" class="btn btn-ghost" data-action="renew" data-impact>${ic('clock')}<span>Продлить подписку</span></button>`
        : (!S.auth ? tgButton(botLink('renew'), 'Продлить подписку', 'btn btn-ghost') : '');
    return `
      <header class="page-head">
        <h1 class="page-title">Помощь</h1>
        <p class="page-lead">${typo('Поддержка, данные роутера и ответы на частые вопросы.')}</p>
      </header>

      <section class="help-hero" aria-labelledby="h-support">
        <h2 id="h-support">Поддержка в Telegram</h2>
        <p>${typo('Опишите, что случилось, — ответит живой человек.')}</p>
        <div class="help-actions">
          ${sup ? tgButton(sup, 'Написать в поддержку') : (S.auth && !S.home && !S.homeErr ? skel('skel-btn') : `<p class="help-none">${typo('Контакт поддержки сейчас не указан. Напишите в бот, из которого открыли приложение.')}</p>`)}
          ${renewBtn}
        </div>
        ${handle ? `<span class="help-handle">Поддержка — ${esc(handle)}</span>` : ''}
      </section>

      <section class="sec" aria-labelledby="h-data">
        ${secHead('h-data', 'Данные роутера', 'Заводские значения — пригодятся при настройке.')}
        <div class="kv">
          ${kvRow('Адрес панели', mono(RF.panelIp), RF.panelIp, 'адрес панели')}
          ${RF.panelHost ? kvRow('Короткий адрес', mono(RF.panelHost), RF.panelHost, 'адрес ' + RF.panelHost) : ''}
          ${kvRow('Логин, пароль', `${mono(RF.panelLogin)}<span class="kv-sep">/</span>${mono(RF.panelPassword)}`)}
          ${kvRow('Сети Wi‑Fi', nets)}
          ${kvRow('Пароль Wi‑Fi', mono(RF.wifiPassword), RF.wifiPassword, 'пароль Wi‑Fi')}
          ${RF.macPage ? kvRow('Где MAC-адрес', mono(RF.macPage), RF.macPage, 'адрес страницы с MAC') : ''}
        </div>
      </section>

      <section class="sec" aria-labelledby="h-guide">
        ${secHead('h-guide', 'Памятка')}
        ${rows(C.guide || [], rich)}
      </section>

      ${faq.length ? `
      <section class="sec" aria-labelledby="h-faq">
        ${secHead('h-faq', 'Частые вопросы')}
        <div class="qa">${faq.map((f, i) => accItem('faq-' + i, '', f.question, tx(f.answer))).join('')}</div>
      </section>` : ''}`;
  }

  function renderHelp() { viewEl.help.innerHTML = viewHelp(); }

  function syncTopSupport() {
    const a = $('#top-support');
    const url = supportLink();
    if (url) {
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener';
      a.setAttribute('aria-label', 'Написать в поддержку');
    } else {
      a.href = '#help';
      a.removeAttribute('target');
      a.setAttribute('aria-label', 'Помощь и поддержка');
    }
  }

  /* ───────────── Телеграм: отклик, ссылки ───────────── */

  function haptic(type) {
    if (!can('6.1') || !tg.HapticFeedback) return;
    try {
      if (type === 'select') tg.HapticFeedback.selectionChanged();
      else if (type === 'success' || type === 'error' || type === 'warning') tg.HapticFeedback.notificationOccurred(type);
      else tg.HapticFeedback.impactOccurred(type === 'medium' ? 'medium' : 'light');
    } catch (e) { /* старый клиент — без отклика */ }
  }

  // local — адрес из домашней сети (192.168.14.1): встроенный браузер Telegram туда не ходит,
  // поэтому только во внешний браузер, без мгновенного просмотра
  function openExternal(href, local) {
    const url = safeUrl(href);
    if (!url) return false;
    try {
      if (!inTg) throw new Error('not telegram');
      if (/^https:\/\/t\.me\//i.test(url)) tg.openTelegramLink(url);
      else tg.openLink(url, local ? { try_instant_view: false } : undefined);
    } catch (e) {
      window.open(url, '_blank', 'noopener');
    }
    return true;
  }

  function initTelegram() {
    if (!tg) return;
    try { tg.ready(); } catch (e) { /* нет — и ладно */ }
    try { tg.expand(); } catch (e) { /* нет — и ладно */ }
    if (!inTg) return;
    document.documentElement.classList.add('is-tg');
    // Тема одна, тёмная: красим шапку и низ Telegram в цвет фона, независимо от темы клиента
    try {
      if (can('6.1')) {
        tg.setHeaderColor('#060A16');
        tg.setBackgroundColor('#060A16');
      }
      if (can('7.10') && tg.setBottomBarColor) tg.setBottomBarColor('#060A16');
      // Свайп вниз закрывает приложение и мешает прокрутке — отключаем, где можно
      if (can('7.7') && tg.disableVerticalSwipes) tg.disableVerticalSwipes();
    } catch (e) { /* старый клиент */ }
    if (can('6.1') && tg.BackButton) {
      try { tg.BackButton.onClick(onBack); } catch (e) { /* без кнопки «назад» */ }
    }
    // Вернулись из браузера (оплата, панель): router.js перечитает срок
    try { if (typeof tg.onEvent === 'function') tg.onEvent('activated', () => emit('resume')); } catch (e) { /* старый клиент */ }
  }

  /* ───────────── Навигация по вкладкам ───────────── */

  const VIEWS = ['home', 'models', 'router', 'help'];
  const screen = $('#screen');
  const topBar = $('#top');
  const viewEl = {};
  VIEWS.forEach((v) => { viewEl[v] = $('#view-' + v); });
  const views = {};           // обработчики вкладок, которые живут в других файлах (router.js)
  const scrollPos = {};
  let current = null;

  // #setup — прежняя вкладка «Подключить»: старые ссылки открывают подключение внутри «Роутера».
  // Telegram дописывает к адресу #tgWebAppData=… — это главная.
  function parseRoute() {
    const h = (location.hash || '').replace(/^#\/?/, '').split(/[?&/]/)[0];
    if (h === 'setup') return { view: 'router', sub: 'guide' };
    if (h === 'router-demo') return { view: 'router', sub: 'demo' };
    return { view: VIEWS.indexOf(h) >= 0 ? h : 'home', sub: '' };
  }

  function syncTop() {
    topBar.classList.toggle('is-scrolled', screen.scrollTop > 4);
    // Липкий выбор срока: подложка нужна, только когда он прилип к верху
    const sticky = current === 'models' ? $('.plan-sticky', viewEl.models) : null;
    if (sticky) sticky.classList.toggle('is-stuck', sticky.getBoundingClientRect().top <= screen.getBoundingClientRect().top + 1);
  }

  function show(route, initial) {
    const name = route.view;
    const prev = current;
    if (name !== prev) {
      if (prev) {
        scrollPos[prev] = screen.scrollTop;
        viewEl[prev].hidden = true;
        if (views[prev] && views[prev].hide) views[prev].hide();
      }
      const el = viewEl[name];
      el.classList.remove('enter-l', 'enter-r');
      el.hidden = false;
      if (!initial && prev) {
        void el.offsetWidth; // перезапуск анимации въезда
        el.classList.add(VIEWS.indexOf(name) > VIEWS.indexOf(prev) ? 'enter-r' : 'enter-l');
      }
      screen.scrollTop = scrollPos[name] || 0;
      current = name;
      $$('.tab').forEach((t) => {
        const isOn = t.dataset.tab === name;
        t.classList.toggle('is-active', isOn);
        if (isOn) t.setAttribute('aria-current', 'page'); else t.removeAttribute('aria-current');
      });
    }
    if (views[name] && views[name].show) views[name].show(route.sub, name !== prev);
    syncTop();
    syncBack();
  }

  // Родная «назад»: закрывает лист, потом подэкран, потом ведёт на главную
  function syncBack() {
    if (!can('6.1') || !tg.BackButton) return;
    const r = parseRoute();
    const need = !!sheet || r.view !== 'home' || !!r.sub;
    try { if (need) tg.BackButton.show(); else tg.BackButton.hide(); } catch (e) { /* старый клиент */ }
  }
  function onBack() {
    if (sheet) { sheet.close(); return; }
    const r = parseRoute();
    if (views[r.view] && views[r.view].back && views[r.view].back(r.sub)) return;
    location.hash = '#home';
  }

  /* ───────────── Листы ───────────── */

  let sheet = null;
  let sheetSeq = 0;
  const shell = () => [topBar, screen, $('#tabbar')];

  // Свой лист, а не confirm()/showPopup: подтверждение с пояснением, кнопками в стиле приложения
  // и работает на любой версии Telegram. Открыт всегда один: новый заменяет прежний.
  function openSheet(opts) {
    if (sheet) sheet.close(true);
    const id = 'sheet-t-' + (++sheetSeq);
    const layer = document.createElement('div');
    layer.className = 'sheet-layer';
    layer.innerHTML = `
      <div class="sheet-backdrop" data-sheet-close></div>
      <section class="sheet${opts.cls ? ' ' + opts.cls : ''}" role="dialog" aria-modal="true" aria-labelledby="${id}" tabindex="-1">
        <div class="sheet-grip" aria-hidden="true"><i></i></div>
        <header class="sheet-head">
          <h2 class="sheet-title" id="${id}">${tx(opts.title || '')}</h2>
          <button type="button" class="sheet-x" data-sheet-close aria-label="Закрыть">${ic('close')}</button>
        </header>
        <div class="sheet-body"></div>
      </section>`;
    $('#app').appendChild(layer);
    const box = $('.sheet', layer);
    const body = $('.sheet-body', layer);
    const opener = document.activeElement;
    shell().forEach((el) => { el.inert = true; el.setAttribute('aria-hidden', 'true'); });
    // Тост поднимается над листом: иначе «Не вышло скопировать» из листа никто бы не увидел
    $('#app').classList.add('has-sheet');

    const ctl = {
      layer, el: box, body,
      closed: false,
      setTitle(t) { $('.sheet-title', layer).textContent = t; },
      close(instant) {
        if (ctl.closed) return;
        ctl.closed = true;
        if (sheet === ctl) sheet = null;
        if (!sheet) {
          shell().forEach((el) => { el.inert = false; el.removeAttribute('aria-hidden'); });
          $('#app').classList.remove('has-sheet');
        }
        document.removeEventListener('keydown', onKey, true);
        if (opts.onClose) { try { opts.onClose(); } catch (e) { /* лист закрывается в любом случае */ } }
        const remove = () => { if (layer.parentNode) layer.parentNode.removeChild(layer); };
        if (instant || reducedMotion()) remove();
        else { layer.classList.remove('is-open'); layer.classList.add('is-closing'); setTimeout(remove, 280); }
        if (!sheet && opener && opener.focus && document.contains(opener)) { try { opener.focus({ preventScroll: true }); } catch (e) { /* фокус не вернуть — не страшно */ } }
        syncBack();
      }
    };

    // Фокус не уходит из листа: Tab по кругу, Escape закрывает
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); ctl.close(); return; }
      if (e.key !== 'Tab') return;
      const f = $$('button:not([disabled]), a[href], input:not([disabled]), textarea, [tabindex]:not([tabindex="-1"])', box)
        .filter((x) => x.offsetParent !== null);
      if (!f.length) { e.preventDefault(); box.focus(); return; }
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && (document.activeElement === first || document.activeElement === box)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
    document.addEventListener('keydown', onKey, true);
    layer.addEventListener('click', (e) => { if (e.target.closest('[data-sheet-close]')) ctl.close(); });

    // Свайп вниз за ручку, шапку или по содержимому, прокрученному до верха
    let y0 = null, dy = 0, t0 = 0;
    box.addEventListener('touchstart', (e) => {
      const onHead = e.target.closest('.sheet-grip, .sheet-head');
      if (!onHead && body.scrollTop > 0) return;
      if (e.target.closest('input, textarea, .switch')) return;
      y0 = e.touches[0].clientY; dy = 0; t0 = Date.now();
    }, { passive: true });
    box.addEventListener('touchmove', (e) => {
      if (y0 == null) return;
      dy = e.touches[0].clientY - y0;
      if (dy <= 0) { box.style.transform = ''; return; }
      if (e.cancelable) e.preventDefault();
      box.style.transition = 'none';
      box.style.transform = `translateY(${dy}px)`;
    }, { passive: false });
    box.addEventListener('touchend', () => {
      if (y0 == null) return;
      const fast = dy > 40 && Date.now() - t0 < 250;
      box.style.transition = '';
      box.style.transform = '';
      y0 = null;
      if (dy > 110 || fast) ctl.close();
    });

    sheet = ctl;
    // Содержимое — после возврата: обработчики листа ссылаются на его же контроллер
    if (opts.render) queueMicrotask(() => { if (!ctl.closed) opts.render(body, ctl); });
    requestAnimationFrame(() => {
      layer.classList.add('is-open');
      const first = $('[autofocus]', box);
      try { (first || box).focus({ preventScroll: true }); } catch (e) { /* без фокуса */ }
    });
    syncBack();
    return ctl;
  }

  /* ───────────── Числа и анимации ───────────── */

  // Число плавно доезжает до нового значения
  function tween(el, to) {
    const from = Number(el.dataset.v);
    // data-bare — число без знака валюты (в расшифровке «роутер + подписка» ₽ стоит только у суммы)
    const fmt = 'bare' in el.dataset ? num : (n) => money(n);
    el.dataset.v = String(to);
    cancelAnimationFrame(el._raf || 0);
    if (!Number.isFinite(from) || from === to || reducedMotion()) {
      el.textContent = fmt(to);
      return;
    }
    const t0 = performance.now(), dur = 450;
    const step = (now) => {
      const k = Math.min(1, (now - t0) / dur);
      const e = 1 - Math.pow(1 - k, 3);
      el.textContent = fmt(Math.round(from + (to - from) * e));
      if (k < 1) el._raf = requestAnimationFrame(step);
    };
    el._raf = requestAnimationFrame(step);
    restartAnim(el, 'bump');
  }

  function restartAnim(el, cls) {
    el.classList.remove(cls);
    void el.offsetWidth;
    el.classList.add(cls);
  }

  function setPlan(id) {
    if (id === S.plan || !S.shop) return;
    S.plan = id;
    haptic('select');
    const p = currentPlan();
    const seg = $('.seg', viewEl.models);
    seg.style.setProperty('--i', String(S.shop.plans.indexOf(p)));
    $$('.seg-btn', seg).forEach((b) => {
      const isOn = b.dataset.plan === id;
      b.setAttribute('aria-checked', String(isOn));
      b.tabIndex = isOn ? 0 : -1;
    });
    const info = $('#plan-info');
    info.innerHTML = planInfo(p);
    restartAnim(info, 'is-swap');
    $$('[data-plan-sr]', viewEl.models).forEach((el) => { el.textContent = planFor(p); });
    $$('[data-plan-price]', viewEl.models).forEach((el) => tween(el, p.price));
    $$('[data-total]', viewEl.models).forEach((el) => tween(el, Number(el.dataset.base) + p.price));
  }

  /* ───────────── Копирование и тост ───────────── */

  let toastTimer = 0;
  function toast(msg, ok = true) {
    const el = $('#toast');
    el.innerHTML = ic(ok ? 'check' : 'info') + `<span>${esc(msg)}</span>`;
    el.classList.toggle('is-warn', !ok);
    el.classList.add('is-on');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('is-on'), ok ? 1900 : 3200);
  }

  function copyFallback(text) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;pointer-events:none;';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    ta.remove();
    return ok;
  }

  function copy(text, btn, what) {
    const ok = () => {
      toast(what ? `${what} скопирован` : 'Скопировано');
      haptic('impact');
      if (btn) {
        const was = btn.innerHTML;
        btn.classList.add('is-copied');
        // У крупной кнопки с подписью остаётся подпись: одна галочка посреди кнопки выглядела бы поломкой
        btn.innerHTML = btn.classList.contains('btn') ? `${ic('check')}<span>Скопировано</span>` : ic('check');
        setTimeout(() => { btn.classList.remove('is-copied'); btn.innerHTML = was; }, 1400);
      }
    };
    const fail = () => { if (copyFallback(text)) ok(); else toast('Не вышло — выделите и скопируйте вручную', false); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(ok, fail);
    else fail();
  }

  /* ───────────── События ───────────── */

  document.addEventListener('click', (e) => {
    const t = e.target.closest('a, button');
    if (!t || t.disabled || t.getAttribute('aria-disabled') === 'true') return;

    if (t.tagName === 'A') {
      const href = t.getAttribute('href') || '';
      if (t.dataset.tab && t.dataset.tab === current && !parseRoute().sub) {
        // повторное нажатие на активную вкладку — наверх
        e.preventDefault();
        screen.scrollTo({ top: 0, behavior: smooth() });
        return;
      }
      if (t.hasAttribute('data-select')) haptic('select');
      if (t.hasAttribute('data-impact')) haptic('impact');
      if (/^https?:\/\//i.test(href)) {
        e.preventDefault();
        openExternal(href, t.hasAttribute('data-local'));
      }
      return;
    }

    const d = t.dataset;
    if ('acc' in d) setAcc(t.closest('.acc'), !t.closest('.acc').classList.contains('is-open'));
    else if ('check' in d) toggleStep(Number(d.check), t);
    else if (d.plan) setPlan(d.plan);
    else if (d.ctype) setCtype(d.ctype, t);
    else if ('copy' in d) copy(d.copy, t, d.copyWhat);
    else if ('resetSteps' in d) resetSteps();
    else if (d.go) location.hash = d.go;
    else if (d.retry === 'shop') loadShop();
    else if (d.action === 'renew') { haptic('impact'); if (views.router && views.router.openRenew) views.router.openRenew(); }
  });

  // Стрелки внутри выбора срока, типа подключения и других групп
  document.addEventListener('keydown', (e) => {
    const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'];
    if (keys.indexOf(e.key) < 0 || !e.target.closest) return;
    const group = e.target.closest('[role="radiogroup"], [role="tablist"]');
    if (!group) return;
    const items = $$('[role="radio"], [role="tab"]', group).filter((x) => !x.disabled);
    const i = items.indexOf(e.target);
    if (i < 0) return;
    e.preventDefault();
    let n = i;
    if (e.key === 'Home') n = 0;
    else if (e.key === 'End') n = items.length - 1;
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') n = (i - 1 + items.length) % items.length;
    else n = (i + 1) % items.length;
    items[n].focus();
    // Выбор сервера и роутера идёт на сервер (и тратит попытки) — стрелки там только двигают фокус,
    // выбирает Enter или пробел
    if (group.dataset.arrows !== 'focus') items[n].click();
  });

  window.addEventListener('hashchange', () => {
    // Переход по ссылке при открытом листе — лист закрываем, иначе он висел бы поверх другого экрана
    if (sheet) sheet.close(true);
    show(parseRoute());
  });
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') emit('resume'); });

  /* ───────────── Запуск ───────────── */

  // Заставки в разметке нет: обычно шрифты (локальные, с preload) готовы к запуску скрипта,
  // и экран виден сразу. Ждём их не дольше 150 мс, чтобы заголовки не прыгали со шрифта
  // на шрифт; если не успели — показываем заставку, пока не подъедут (но не дольше секунды).
  const FONT_PROBES = ['700 16px Unbounded', '400 16px "Golos Text"'];
  const SPLASH_AFTER = 150, SPLASH_MAX = 1000;

  function fontsLoaded() {
    try { return !document.fonts || FONT_PROBES.every((f) => document.fonts.check(f, 'Тт')); } catch (e) { return true; }
  }

  function showSplash() {
    if (document.getElementById('splash')) return;
    const s = document.createElement('div');
    s.className = 'splash';
    s.id = 'splash';
    s.setAttribute('aria-hidden', 'true');
    s.innerHTML = '<div class="splash-mark"><img src="/static/miniapp2/logo-192.png?v=1" alt="" width="192" height="192"></div>' +
      '<div class="splash-bar"><i></i></div>';
    document.body.appendChild(s);
  }

  function hideSplash() {
    document.documentElement.classList.remove('is-booting');
    const s = document.getElementById('splash');
    if (!s) return;
    s.classList.add('is-hiding');
    setTimeout(() => { if (s.parentNode) s.parentNode.removeChild(s); }, 400);
  }

  function waitFonts() {
    if (fontsLoaded()) return;
    const html = document.documentElement;
    html.classList.add('is-booting'); // экран скрыт, но не дольше SPLASH_AFTER
    const loads = Promise.all(FONT_PROBES.map((f) => document.fonts.load(f, 'Тт'))).catch(() => null);
    const timer = setTimeout(showSplash, SPLASH_AFTER);
    Promise.race([loads, new Promise((r) => setTimeout(r, SPLASH_MAX))])
      .then(() => { clearTimeout(timer); hideSplash(); });
  }

  // Общее для router.js: форматы, кусочки разметки, листы, ссылки, данные главной
  const Titan = {
    C, API, tg, inTg, S,
    $, $$, esc, tx, typo, ic, mono, plural, rich, store,
    money, toNum, num, parseDate, dayMonth, daysLeft, ago, seenAt, duration, bytes, safeUrl,
    specAt, routerArt, shapeFor, failCard, skel, spinner, linkRow, tgButton, kvRow, secHead,
    guideHTML, supportLink, supportHandle, botLink, termOf, otherSub, hasRouter,
    openSheet, toast, copy, haptic, openExternal, restartAnim, smooth,
    on, emit, views, viewEl, screen,
    route: parseRoute,
    current: () => current,
    renderMine,
    syncBack
  };
  window.Titan = Titan;

  function init() {
    initTelegram();
    if (!S.auth) loadShop();
    renderHomeView();
    renderShop();
    renderHelp();
    syncTopSupport();
    on('router', onRouter);
    if (views.router && views.router.init) views.router.init();
    show(parseRoute(), true);
    screen.addEventListener('scroll', syncTop, { passive: true });
    waitFonts();
    if (S.auth) {
      loadHome();
      loadShop();
    }
  }

  let started = false;
  const start = () => { if (!started) { started = true; init(); } };
  document.addEventListener('DOMContentLoaded', start);
  window.addEventListener('load', start);
})();
