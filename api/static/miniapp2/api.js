/*
 * Titan — разговор с сервером: ручки /app/api/* того же домена (CORS нет, поэтому только свой адрес).
 *
 * Подпись Telegram едет в заголовке X-Telegram-Init-Data на каждом запросе, включая GET:
 * кто спрашивает, сервер узнаёт только по ней, а такие поля в теле всё равно затирает.
 * Ответ читаем текстом: на 502/504 nginx присылает HTML, и r.json() упал бы на разборе.
 * Ни одно действие не повторяем сами: команда могла дойти до роутера, а ответ — потеряться.
 */
(() => {
  'use strict';

  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = () => (tg && typeof tg.initData === 'string' ? tg.initData : '');

  const BASE = '/app/api';
  // nginx режет запрос на 30 с, поэтому ждём чуть дольше: успеть получить его 504, а не свой обрыв
  const TIMEOUT = 35000;

  const plural = (n, one, few, many) => {
    const a = Math.abs(n) % 100, b = a % 10;
    if (a > 10 && a < 20) return many;
    if (b > 1 && b < 5) return few;
    return b === 1 ? one : many;
  };

  // Технические коды из поля error — человеческими словами. Код сам по себе клиенту ничего не скажет,
  // а «not_found» на экране роутера пугал бы сильнее, чем есть на деле.
  const CODES = {
    not_found: 'Сейчас это недоступно. Загляните чуть позже — или напишите в бот.',
    invalid_request: 'Приложение отправило непонятный запрос. Закройте его и откройте заново.',
    internal_error: 'На сервере что-то сломалось. Попробуйте через минуту.',
    'Not Found': 'Эта функция сейчас недоступна. Закройте приложение и откройте заново.',
    'Method Not Allowed': 'Эта функция сейчас недоступна. Закройте приложение и откройте заново.'
  };
  const hasCyr = (s) => /[а-яё]/i.test(String(s || ''));

  class ApiError extends Error {
    constructor(message, info) {
      super(message);
      this.name = 'ApiError';
      this.kind = info.kind;          // network | timeout | slow | http | dropped (не отправлен)
      this.status = info.status || 0;
      this.code = info.code || '';
      this.path = info.path || '';
      this.requestId = info.requestId || '';
    }
  }

  function httpText(status, code) {
    // 401: тексты сервера бывают техническими («Подпись не сошлась») — человеку нужно одно действие
    if (status === 401) return 'Вход устарел. Закройте и откройте приложение заново.';
    if (CODES[code]) return CODES[code];
    // Тексты 403 и прочие готовые фразы сервера — по-русски; английский код показывать нельзя
    if (hasCyr(code)) return code;
    return `Сейчас не получилось (${status}). Попробуйте ещё раз.`;
  }

  const slowText = (path) => (/^\/router/.test(path)
    ? 'Роутер отвечает долго. Проверьте результат через минуту.'
    : 'Сервер отвечает долго. Попробуйте через минуту.');

  /* ───────────── Пример без сервера ───────────── */

  // Демо-режим подменяет ручки роутера и продления: ни один такой запрос не уходит, ответы собирает
  // router.js. Витрину и главную пример не трогает — они живут своей жизнью.
  let demo = null;
  const DEMO_PATHS = /^\/(router|renew)(\/|\?|$)/;
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));

  async function viaDemo(method, path, body) {
    const res = await demo(method, path, body);
    await wait(res && res.__delay != null ? res.__delay : 450 + Math.random() * 500);
    if (res && res.__status) {
      throw new ApiError(httpText(res.__status, res.body && res.body.error), { kind: 'http', status: res.__status, code: res.body && res.body.error, path });
    }
    return JSON.parse(JSON.stringify(res && res.body !== undefined ? res.body : res));
  }

  /* ───────────── Запрос ───────────── */

  async function request(path, opts = {}) {
    const isPost = opts.body !== undefined;
    const method = isPost ? 'POST' : 'GET';
    if (demo && DEMO_PATHS.test(path)) return viaDemo(method, path, opts.body);

    const headers = { 'X-Telegram-Init-Data': initData() };
    if (isPost) headers['Content-Type'] = 'application/json';
    const ctl = typeof AbortController === 'function' ? new AbortController() : null;
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; if (ctl) ctl.abort(); }, opts.timeout || TIMEOUT);

    let r, text = '';
    try {
      r = await fetch(BASE + path, {
        method,
        headers,
        body: isPost ? JSON.stringify(opts.body || {}) : undefined,
        signal: ctl ? ctl.signal : undefined,
        credentials: 'same-origin',
        cache: 'no-store'
      });
      text = await r.text();
    } catch (e) {
      clearTimeout(timer);
      if (timedOut) throw new ApiError(slowText(path), { kind: 'timeout', path });
      throw new ApiError('Нет связи. Проверьте интернет и попробуйте ещё раз.', { kind: 'network', path });
    }
    clearTimeout(timer);

    const requestId = (r.headers && r.headers.get('X-Request-Id')) || '';
    let data;
    try { data = JSON.parse(text); } catch (e) { data = undefined; }
    if (!data || typeof data !== 'object') {
      // HTML nginx на 502/504 или обрыв посреди ответа: действие на сервере могло доделаться
      throw new ApiError(slowText(path), { kind: 'slow', status: r.status, path, requestId });
    }
    if (!r.ok) {
      const code = typeof data.error === 'string' ? data.error : '';
      throw new ApiError(httpText(r.status, code), { kind: 'http', status: r.status, code, path, requestId });
    }
    return data;
  }

  /* ───────────── Очередь к роутеру ───────────── */

  // Команды по туннелю одному роутеру — строго по одной: три сессии разом забивают туннель,
  // и роутер не отвечает ни на одну. Ручки разных роутеров друг друга не ждут.
  const queues = new Map();
  function ssh(deviceId, path, opts) {
    const prev = queues.get(deviceId) || Promise.resolve();
    // Пример или сервер — решаем в момент нажатия: команда, поставленная в примере и дождавшаяся
    // очереди уже после его закрытия, ушла бы на настоящий роутер
    const mode = demo;
    const run = prev.then(() => {
      if (mode !== demo) throw new ApiError('Пример закрыт — команда не отправлена.', { kind: 'dropped', path });
      return request(path, opts);
    });
    queues.set(deviceId, run.catch(() => null));
    return run;
  }

  /* ───────────── Отказы с ответом 200 ───────────── */

  // Тексты — из старого приложения: их уже читали клиенты, и в поддержку с ними не приходили
  function reason(res) {
    const e = res && res.error;
    if (e === 'too_often') {
      const sec = Number(res.retry_after);
      if (sec > 0) {
        const m = Math.max(1, Math.ceil(sec / 60));
        return `Слишком много переключений подряд — каждое ненадолго прерывает интернет дома. Подождите ${m} ${plural(m, 'минуту', 'минуты', 'минут')}.`;
      }
      return 'Слишком часто. Подождите и попробуйте ещё раз.';
    }
    if (e === 'offline') return 'Роутер сейчас не на связи — команде некуда прийти.';
    if (e === 'unreachable') return 'Роутер не ответил. Попробуйте позже.';
    if (e === 'unsupported') return 'Управление сервером сейчас недоступно.';
    // refused и bad_site всегда несут готовый русский текст — показываем как есть, текстом
    if (res && typeof res.message === 'string' && res.message) return res.message;
    return 'Роутер не ответил. Попробуйте позже.';
  }

  // Ошибка запроса на экране действия: 404 при видимом роутере — «сиротский» или отвязанный роутер
  function actionError(err) {
    if (err && err.status === 404) return 'Это действие сейчас недоступно для этого роутера. Напишите в поддержку.';
    return (err && err.message) || 'Сейчас не получилось. Попробуйте ещё раз.';
  }

  window.TitanAPI = {
    request,
    ssh,
    reason,
    actionError,
    ApiError,
    plural,
    hasAuth: () => !!initData(),
    useDemo(handler) { demo = typeof handler === 'function' ? handler : null; queues.clear(); },
    isDemo: () => !!demo
  };
})();
