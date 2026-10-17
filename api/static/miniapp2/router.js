/*
 * Titan — вкладка «Роутер»: состояние, подписка, доступ, Wi‑Fi, кто в сети, проверка сайта,
 * перезагрузка, обновление прошивки, панель и продление.
 *
 * Источник экрана — GET /app/api/router: только база и срок из панели, без похода на роутер.
 * Всё, что идёт на роутер по туннелю (сервер и доступ, Wi‑Fi, устройства, команды), зовём либо
 * по нажатию, либо один раз после отрисовки — и строго по одному на роутер (TitanAPI.ssh).
 * Номер роутера всегда берём из последнего ответа: 0 сервер понимает как «самый новый роутер»,
 * и экран с кнопкой могли бы смотреть на разные роутеры.
 */
(() => {
  'use strict';

  const T = window.Titan;
  if (!T) return;
  const { API, C, $, esc, tx, typo, ic, mono, plural, money, parseDate, dayMonth, daysLeft, ago, seenAt, duration, bytes, safeUrl, termOf, otherSub } = T;
  const view = T.viewEl.router;

  const R = {
    data: null,       // последний ответ GET /router
    err: null,
    state: 'idle',    // idle | loading | ok | error
    loadedAt: 0,
    want: 0,          // какой роутер показываем (router.id из ответа)
    switching: 0,     // на какой роутер переключаемся прямо сейчас
    nodes: {},        // номер роутера → состояние блока «Доступ»
    renew: null,      // ответ GET /renew — для полосы остатка и листа продления
    reboot: {},       // номер роутера → когда отправили перезагрузку
    update: {},       // номер роутера → когда запустили обновление
    unsure: {},       // номер роутера → { kind, at }: ответ на команду не дошёл, она могла уйти
    timers: {},
    demo: false,
    saved: null,      // настоящие данные, пока смотрим пример
    sub: '',          // '' | 'guide'
    mainScroll: 0,
    more: false,      // раскрыто ли «Подробнее» в герое
    recheck: ''       // в каком состоянии героя нажали «Проверить ещё раз» ('cmd' — после команды) — для ответа тостом
  };

  const REBOOT_MS = 90000;      // столько роутер обычно молчит после перезагрузки
  const UPDATE_MS = 6 * 60000;  // обновление ставится в фоне и само перезагружает роутер

  const cur = () => (R.data && R.data.router) || null;
  // Номер роутера для команды: только целое из ответа сервера, никогда не 0 и не «57.0»
  const did = (r) => (r && Number.isInteger(r.id) && r.id > 0 ? r.id : 0);
  const routers = () => (R.data && Array.isArray(R.data.routers) ? R.data.routers : []);
  const isGone = (r) => r && (r.status === 'revoked' || r.status === 'blocked');
  const isRebooting = (r) => !!R.reboot[did(r)] && Date.now() - R.reboot[did(r)] < REBOOT_MS + 30000;
  const isUpdating = (r) => !!R.update[did(r)] && Date.now() - R.update[did(r)] < UPDATE_MS;
  const isUnsure = (r) => {
    const u = R.unsure[did(r)];
    return !!u && Date.now() - u.at < (u.kind === 'update' ? UPDATE_MS : REBOOT_MS);
  };
  const minsLeft = (since, ms) => Math.max(1, Math.ceil((ms - (Date.now() - since)) / 60000));

  // Почему действие по туннелю сейчас недоступно: null — доступно; label — подпись плитки (когда
  // заработает), toast — ответ на нажатие. Обновление ставится в фоне до 6 минут, и сервер повтор
  // не остановит: перезагрузка посреди установки или второй запуск ей вредят. Неизвестный исход
  // команды — то же самое: повтор в один тап означал бы вторую перезагрузку
  function lockOf(r, act) {
    const id = did(r);
    if (isRebooting(r)) {
      return act === 'reboot' ? { label: 'Уже перезагружается', toast: 'Роутер уже перезагружается' }
        : { label: `Вернётся через ~${minsLeft(R.reboot[id], REBOOT_MS)} мин`, toast: 'Роутер перезагружается — вернётся через пару минут' };
    }
    if (!r.online) return { label: 'Когда выйдет на связь', toast: 'Станет доступно, когда роутер выйдет на связь' };
    if (act !== 'reboot' && act !== 'update') return null;
    if (isUpdating(r)) {
      return { label: act === 'update' ? 'Уже обновляется' : `Идёт обновление, ~${minsLeft(R.update[id], UPDATE_MS)} мин`,
        toast: 'Идёт обновление — роутер сам перезагрузится через несколько минут' };
    }
    if (isUnsure(r)) {
      return { label: R.unsure[id].kind === 'update' ? 'Подождите несколько минут' : 'Подождите пару минут',
        toast: 'Прошлая команда могла дойти — проверьте роутер через пару минут' };
    }
    return null;
  }
  const support = () => T.supportLink(R.data && R.data.support_url);
  const tail = (mac) => String(mac || '').slice(-5);
  const btnBusy = (label) => `${T.spinner()}<span>${esc(label)}</span>`;

  /* ───────────── Загрузка ───────────── */

  // Номер последнего запроса экрана: ответ на устаревший (обновили, а потом переключили роутер,
  // или включили и выключили пример) не должен подменить экран и номер для команд
  let loadSeq = 0;

  async function load(id, opts = {}) {
    const seq = ++loadSeq;
    const ask = Number.isInteger(id) && id > 0 ? id : 0;
    // Первый раз номера ещё нет — спрашиваем без параметра, сервер развернёт самый новый роутер
    const path = ask ? `/router?device_id=${ask}` : '/router';
    R.state = 'loading';
    if (!opts.silent) render();
    try {
      const d = await API.request(path, { timeout: 15000 });
      if (seq !== loadSeq) return;
      // Чужой или пропавший номер сервер не отвергает, а молча разворачивает самый новый роутер
      if (ask && d.router && d.router.id !== ask) T.toast('Этого роутера больше нет среди ваших — показываем другой', false);
      R.data = d;
      R.err = null;
      R.want = did(d.router);
      R.state = 'ok';
      R.loadedAt = Date.now();
    } catch (e) {
      if (seq !== loadSeq) return;
      R.err = e;
      R.state = R.data ? 'ok' : 'error';
      if (R.data && !opts.quiet) T.toast(e.message, false);
    }
    R.switching = 0;
    render();
    T.emit('router', summary().data);
    afterLoad();
    // «Я проверил — обновить» на неизменившемся экране выглядело бы как кнопка, которая не работает
    const was = R.recheck;
    R.recheck = '';
    const r = cur();
    if (was && r && R.state === 'ok' && !R.err && !isGone(r)) {
      if ((was === 'off' || was === 'wait') && r.online) T.toast('Роутер на связи');
      else if (was === 'off' && !r.online) T.toast('Роутер пока молчит. Проверьте ещё раз через пару минут', false);
      else if (was === 'wait' && !r.online) T.toast('Роутер пока не выходил на связь', false);
      else if (was === 'activating' && !r.activated) T.toast('Подписка ещё включается — обычно это несколько минут', false);
      else if (was === 'cmd') T.toast(r.online ? 'Роутер на связи' : 'Роутер пока не на связи — если он перезагружается, вернётся через пару минут', !!r.online);
    }
  }

  // После отрисовки: блок «Доступ» (по туннелю) и срок для полосы остатка (из базы).
  // Только когда открыт сам экран роутера: подгрузка карточки для главной не должна
  // гонять сессию на роутер при каждом запуске приложения.
  function afterLoad() {
    if (T.current() !== 'router' || R.sub === 'guide') return;
    const r = cur();
    if (!r || isGone(r) || !r.activated) return;
    const id = did(r);
    // При истёкшей подписке блок «Доступ» всё равно приглушён — сессию на роутер не тратим
    if (id && r.online && !isRebooting(r) && termOf(r).st !== 'expired') {
      const n = R.nodes[id];
      if (!n || n.st === 'offline' || (n.st === 'na' && Date.now() - (n.at || 0) > 120000)) loadNodes(id);
    }
    if (!R.renew || Date.now() - R.renew.at > 120000) loadRenew();
  }

  let renewBusy = false;
  async function loadRenew() {
    if (renewBusy) return;
    renewBusy = true;
    const demo = R.demo;
    try {
      const d = await API.request('/renew');
      // Пример за это время выключили (или включили) — чужой срок в полосу не берём
      if (demo !== R.demo) throw new Error('stale');
      R.renew = { at: Date.now(), data: d };
      const box = $('#r-subs', view);
      const r = cur();
      if (box && r) box.outerHTML = subsBlock(r);
      // Подпись «Продлить через поддержку» в герое зависит от ответа /renew
      if (r && heroMode(r) === 'expired') renderHero(true);
    } catch (e) { /* полоса остатка — украшение, без неё экран полный */ }
    renewBusy = false;
  }

  function summary() {
    if (R.demo) return R.saved ? { state: R.saved.state, data: R.saved.data } : { state: 'idle', data: null };
    return { state: R.state, data: R.data };
  }

  /* ───────────── Доступ: сервис и сервер ───────────── */

  const asList = (x) => (Array.isArray(x) ? x.filter((n) => n && typeof n === 'object') : []);
  function applyNodes(id, res) {
    R.nodes[id] = {
      st: 'ok',
      enabled: res.enabled !== false,
      current: String(res.current == null ? '' : res.current),
      list: asList(res.nodes),
      at: Date.now()
    };
  }

  async function loadNodes(id) {
    // Состояние узлов примера и настоящего роутера живут в разных объектах (startDemo/stopDemo):
    // ответ, пришедший после переключения, в чужой объект не пишем
    const box = R.nodes;
    // Пока перечитываем, помним прошлое «выключен»: иначе герой мигал бы «Всё работает» на время запроса
    const prev = box[id];
    box[id] = { st: 'loading', enabled: prev && prev.st === 'ok' ? prev.enabled : undefined };
    renderAccess();
    let res = null;
    try { res = await API.ssh(id, `/router/nodes?device_id=${id}`); } catch (e) { res = null; }
    if (box !== R.nodes) return;
    if (res && res.ok) applyNodes(id, res);
    else R.nodes[id] = { st: res && res.error === 'offline' ? 'offline' : 'na', at: Date.now() };
    renderAccess();
  }

  const nodeName = (n) => (n.auto ? 'Автовыбор' : String(n.name || n.id || 'Без названия'));
  // Флаг приходит с роутера эмодзи — это данные, показываем как есть; нет флага — значок
  function nodeBadge(n) {
    if (n.auto) return `<span class="nflag nflag--ic">${ic('auto')}</span>`;
    const f = typeof n.flag === 'string' ? n.flag.trim() : '';
    return f && f.length <= 8 ? `<span class="nflag">${esc(f)}</span>` : `<span class="nflag nflag--ic">${ic('globe')}</span>`;
  }

  function accessBlock(r) {
    const id = did(r);
    const head = '<h2 class="rlabel">Доступ</h2>';
    const titleRow = (sw, sub) => `
      <div class="arow">
        <span class="arow-ic">${ic('globe')}</span>
        <span class="arow-body"><b>Зарубежные сервисы</b><span>${tx(sub)}</span></span>
        ${sw}
      </div>`;
    const offSwitch = '<span class="switch switch--ghost" aria-hidden="true"><i></i></span>';
    if (!r.online || isRebooting(r)) {
      return `<section class="rblock" id="r-access">${head}
        <div class="acard is-muted">${titleRow(offSwitch, isRebooting(r) ? 'Станет доступно, когда роутер перезагрузится' : 'Станет доступно, когда роутер выйдет на связь')}</div></section>`;
    }
    // Подписка закончилась: переключатель ничего не решает, зелёный «включено» обманывал бы
    if (termOf(r).st === 'expired') {
      return `<section class="rblock" id="r-access">${head}
        <div class="acard is-muted">${titleRow(offSwitch, 'Заработает после продления')}</div></section>`;
    }
    const n = R.nodes[id];
    if (!n || n.st === 'loading') {
      return `<section class="rblock" id="r-access" aria-busy="true">${head}
        <div class="acard">${titleRow(offSwitch, 'Спрашиваем роутер…')}
          <div class="arow arow--skel">${T.skel('skel-dot')}${T.skel('skel-line w60')}</div>
        </div></section>`;
    }
    if (n.st !== 'ok') {
      // Прошивка без скрипта управления или туннель упал — без красного: роутер при этом работает
      return `<section class="rblock" id="r-access">${head}
        <div class="acard is-muted">
          <div class="arow arow--line">
            <span class="arow-ic">${ic('globe')}</span>
            <span class="arow-body"><span>${typo('Управление сервером сейчас недоступно')}</span></span>
            <button type="button" class="icon-btn icon-btn--sm" data-r="nodes-retry" aria-label="Спросить роутер ещё раз">${ic('refresh')}</button>
          </div>
        </div></section>`;
    }
    const busy = !!n.busy;
    const sw = `<button type="button" class="switch${n.enabled ? ' is-on' : ''}" role="switch" aria-checked="${n.enabled}" aria-label="Зарубежные сервисы" data-r="service"${busy ? ' disabled' : ''}><i></i></button>`;
    const list = n.list;
    const curNode = list.find((x) => String(x.id) === n.current);
    const server = n.enabled && list.length > 1 ? `
      <button type="button" class="arow arow--btn" data-r="nodes"${busy ? ' disabled' : ''}>
        ${curNode ? nodeBadge(curNode) : `<span class="nflag nflag--ic">${ic('globe')}</span>`}
        <span class="arow-body"><span class="arow-k">Страна</span><b>${esc(curNode ? nodeName(curNode) : 'Не выбрана')}</b></span>
        ${ic('chev-right', 'arow-chev')}
      </button>` : '';
    const state = busy
      ? `<p class="aline">${T.spinner()}<span>${n.busy === 'off' ? 'Выключаем…' : n.busy === 'on' ? 'Включаем…' : 'Меняем страну…'}</span></p>`
      : (n.msg ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(n.msg)}</span></p>` : '');
    return `<section class="rblock" id="r-access">${head}
      <div class="acard${n.enabled ? '' : ' is-off'}">
        ${titleRow(sw, n.enabled ? 'Открываются на всех устройствах дома' : 'Выключено — не открываются')}
        ${server}
        ${state}
      </div></section>`;
  }

  function renderAccess() {
    const box = $('#r-access', view);
    const r = cur();
    if (box && r) box.outerHTML = accessBlock(r);
    // Доступ выключили или включили — меняется и вердикт героя; «Включаем…» на его кнопке — тоже
    if (r) renderHero(heroMode(r) === 'svcoff');
  }

  async function setService(on, after) {
    const r = cur();
    const id = did(r);
    const n = R.nodes[id];
    if (!id || !n || n.st !== 'ok' || n.busy) return;
    n.busy = on ? 'on' : 'off';
    n.msg = '';
    renderAccess();
    let ok = false, slow = false;
    try {
      // Только настоящий JSON-boolean: строку "false" сервер прочитал бы как «включить»
      const res = await API.ssh(id, '/router/service', { body: { device_id: id, enabled: on === true } });
      if (res.ok) { applyNodes(id, res); ok = true; }
      else { R.nodes[id].msg = API.reason(res); slow = res.error === 'unreachable'; }
    } catch (e) {
      R.nodes[id].msg = API.actionError(e);
      slow = e.kind === 'slow' || e.kind === 'timeout';
    }
    if (R.nodes[id]) R.nodes[id].busy = false;
    T.haptic(ok ? 'success' : 'error');
    if (ok) T.toast(on ? 'Доступ включён' : 'Доступ выключен');
    renderAccess();
    // Команда могла дойти, а ответ потеряться — перечитываем состояние (это чтение, не повтор действия)
    if (slow) setTimeout(() => loadNodes(id), 1500);
    if (after) after(ok);
  }

  function confirmServiceOff() {
    const sh = T.openSheet({
      title: 'Выключить доступ?',
      render(body) {
        body.innerHTML = `
          <div class="ask">
            <span class="ask-ic ask-ic--warn">${ic('globe')}</span>
            <p class="ask-text">${typo('Зарубежные сервисы перестанут открываться на всех устройствах дома. Российские сайты продолжат работать. Включить обратно можно здесь же — это займёт несколько секунд.')}</p>
          </div>
          <div class="sheet-actions">
            <button type="button" class="btn btn-primary" data-s="yes">Выключить</button>
            <button type="button" class="btn btn-ghost" data-sheet-close>Оставить включённым</button>
          </div>`;
        body.addEventListener('click', (e) => {
          if (!e.target.closest('[data-s="yes"]')) return;
          sh.close();
          setService(false);
        });
      }
    });
  }

  function openNodes() {
    const r = cur();
    const id = did(r);
    const n = R.nodes[id];
    if (!n || n.st !== 'ok') return;
    let picking = -1, err = '';
    const sh = T.openSheet({ title: 'Страна подключения', render(body) { draw(body); body.addEventListener('click', onClick); } });
    function draw(body = sh.body) {
      const st = R.nodes[id] && R.nodes[id].st === 'ok' ? R.nodes[id] : n;
      body.innerHTML = `
        <p class="sheet-lead">${typo('Если что-то грузится медленно, выберите другую страну. Интернет дома замрёт на пару секунд.')}</p>
        <div class="nlist" role="radiogroup" aria-label="Страна подключения" data-arrows="focus">
          ${st.list.map((x, i) => {
            const on = String(x.id) === st.current;
            return `<button type="button" class="nrow${on ? ' is-on' : ''}" role="radio" aria-checked="${on}" data-i="${i}"${picking >= 0 ? ' disabled' : ''}>
              ${nodeBadge(x)}
              <span class="nrow-body"><b>${esc(nodeName(x))}</b>${x.auto ? `<span>${typo('Выберем самую быструю сами')}</span>` : ''}</span>
              ${picking === i ? `<span class="nrow-busy">${T.spinner()}<span>Переключаем…</span></span>` : (on ? `<span class="nrow-check">${ic('check')}</span>` : '')}
            </button>`;
          }).join('')}
        </div>
        ${err ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(err)}</span></p>` : ''}`;
    }
    async function onClick(e) {
      const b = e.target.closest('[data-i]');
      if (!b || picking >= 0) return;
      const st = R.nodes[id];
      if (!st || st.st !== 'ok') return;
      const i = Number(b.dataset.i);
      const node = st.list[i];
      // Повторный выбор текущего — лишний перезапуск сервиса и минус попытка из восьми
      if (!node || String(node.id) === st.current) { sh.close(); return; }
      picking = i;
      err = '';
      st.busy = 'node';
      st.msg = '';
      draw();
      renderAccess();
      let ok = false, slow = false;
      try {
        const res = await API.ssh(id, '/router/node', { body: { device_id: id, node_id: String(node.id) } });
        if (res.ok) { applyNodes(id, res); ok = true; }
        else { err = API.reason(res); slow = res.error === 'unreachable'; }
      } catch (ex) {
        err = API.actionError(ex);
        slow = ex.kind === 'slow' || ex.kind === 'timeout';
      }
      picking = -1;
      if (R.nodes[id]) R.nodes[id].busy = false;
      // Отказ («Подождите 7 минут») остаётся и в блоке «Доступ»: лист закроют, а ждать всё равно надо
      if (!ok && R.nodes[id] && R.nodes[id].st === 'ok') R.nodes[id].msg = err;
      T.haptic(ok ? 'success' : 'error');
      renderAccess();
      if (sh.closed) return;
      draw();
      if (ok) {
        T.toast('Страна: ' + nodeName(node));
        setTimeout(() => sh.close(), 650);
      }
      if (slow) setTimeout(() => loadNodes(id), 1500);
    }
  }

  /* ───────────── Кусочки экрана ───────────── */

  function chips() {
    const list = routers();
    if (list.length < 2) return '';
    const sel = R.switching || R.want;
    return `
      <div class="rchips" role="radiogroup" aria-label="Ваши роутеры" data-arrows="focus">
        ${list.map((x, i) => {
          const on = x.id === sel;
          return `<button type="button" class="rchip${on ? ' is-on' : ''}" role="radio" aria-checked="${on}" data-r="pick" data-i="${i}">
            ${R.switching === x.id ? T.spinner() : `<i class="live-dot${x.online ? '' : ' live-dot--off'}"></i>`}
            <span class="rchip-t">${esc(x.model || 'Роутер')}</span>
            <span class="rchip-mac">${esc(tail(x.mac))}</span>
          </button>`;
        }).join('')}
      </div>`;
  }

  // Срок этого роутера (termOf) — из панели, router.until; «закончилась» — по router.active, часам сервера.
  // Дата и «ещё N дн.» не рвутся посередине строки
  const nb = (s) => String(s).replace(/ /g, ' ');

  // Истёкшую подписку ручка продления не берёт («Подписки нет…») — её продлевают через поддержку.
  // Туда же — когда срок открытого роутера кончился, а подписка клиента (самый дальний срок) — другого
  // роутера: оплата продлила бы её, а этот остался бы без доступа.
  // /renew приходит позже экрана, до него судим по /home: подписка там та же
  function viaSupport() {
    const d = R.renew ? R.renew.data : (R.demo ? null : T.S.home);
    const s = d && d.subscription;
    const r = cur();
    if (!d || !d.has_client || !s || !r || !support()) return false;
    return !s.status || (termOf(r).st === 'expired' && otherSub(R.data, s));
  }
  const renewBtn = (cls) => (viaSupport()
    ? `<button type="button" class="${cls}" data-r="renew">${ic('plane')}<span>Продлить через поддержку</span></button>`
    : `<button type="button" class="${cls}" data-r="renew">${ic('clock')}<span>Продлить</span></button>`);

  // Вердикт героя — из всего, что знаем: связь, срок из панели и переключатель доступа.
  // По одной связи герой при истёкшей подписке горел бы зелёным «На связи», а сервисы не открывались
  function heroMode(r) {
    if (!r.activated) return r.online ? 'activating' : 'wait';
    if (isRebooting(r)) return 'boot';
    if (!r.online) return 'off';
    if (termOf(r).st === 'expired') return 'expired';
    const n = R.nodes[did(r)];
    if (n && (n.st === 'ok' || n.st === 'loading') && n.enabled === false) return 'svcoff';
    return 'on';
  }

  const upShort = (sec) => {
    const s = Math.max(0, Number(sec) || 0), d = Math.floor(s / 86400), h = Math.floor(s / 3600);
    return d > 0 ? `${d} дн.` : h > 0 ? `${h} ч` : `${Math.max(1, Math.floor(s / 60))} мин`;
  };
  const devCell = (r) => {
    const n = Math.max(0, Number(r.clients) || 0);
    return `<div class="rm">${ic('users')}<b>${n}</b><span>${plural(n, 'устройство', 'устройства', 'устройств')} дома</span></div>`;
  };
  const upCell = (r) => (r.uptime_sec > 0 ? `<div class="rm">${ic('clock')}<b>${esc(upShort(r.uptime_sec))}</b><span>без перезагрузки</span></div>` : '');

  // В герое — два показания, понятных без подготовки
  function metrics(r) {
    const cells = [devCell(r), upCell(r)].filter(Boolean);
    return `<div class="rmetrics${cells.length === 1 ? ' is-one' : ''}">${cells.join('')}</div>`;
  }

  // Трафик и нагрузка обычному человеку ничего не говорят — по ТЗ они на экране, но свёрнуты
  function details(r, withMain) {
    const cells = [];
    if (withMain) {
      const n = Math.max(0, Number(r.clients) || 0);
      cells.push(['users', 'В сети', `<b>${n}</b><span>${plural(n, 'устройство', 'устройства', 'устройств')}</span>`]);
      if (r.uptime_sec > 0) cells.push(['clock', 'Без перезагрузки', `<b>${esc(duration(r.uptime_sec))}</b>`]);
    }
    if (r.rx_bytes > 0 || r.tx_bytes > 0) {
      cells.push(['swap', 'Трафик', `<b>↓ ${esc(bytes(r.rx_bytes))}</b><span>↑ ${esc(bytes(r.tx_bytes))}</span>`]);
    }
    if (r.cpu_pct != null || r.ram_pct != null) {
      // null — роутер ещё не сообщал (это не 0%), такую половину просто не показываем
      const label = [r.cpu_pct != null ? 'процессор' : '', r.ram_pct != null ? 'память' : ''].filter(Boolean).join(' · ');
      const value = [r.cpu_pct, r.ram_pct].filter((v) => v != null).map((v) => `${Number(v)}%`).join(' · ');
      cells.push(['gauge', 'Нагрузка', `<b>${esc(value)}</b><span>${esc(label)}</span>`]);
    }
    if (!cells.length) return '';
    return `
      <div class="rmore" id="rh-more" role="region" aria-label="Подробнее о роутере">
        <dl class="rmore-in${cells.length % 2 ? ' is-odd' : ''}">
          ${cells.map(([icon, k, v]) => `<div class="rd"><dt>${ic(icon)}${esc(k)}</dt><dd>${v}</dd></div>`).join('')}
        </dl>
      </div>`;
  }

  function termLine(r) {
    const t = termOf(r);
    if (t.st !== 'ok' && t.st !== 'soon') return '';
    const left = t.left <= 0 ? 'последний день' : `ещё ${t.left} дн.`;
    return `<p class="rhero-term${t.st === 'soon' ? ' is-soon' : ''}">${ic('clock')}<span>Подписка до ${esc(nb(dayMonth(t.until)))} · ${esc(nb(left))}</span></p>`;
  }

  function heroBlock(r) {
    const mode = heroMode(r);
    const polled = parseDate(r.polled_at);
    const model = r.model || 'Ваш роутер';
    const n = R.nodes[did(r)];
    const loading = R.state === 'loading';
    // Пилюля — только там, где несёт своё: «На связи» над «Всё работает», причина над следствием.
    // Где заголовок сам про статус («Роутер молчит»), она бы его дословно повторяла
    let pill = '', title = '', sub = '', cta = '', line = '', foot = 'upd', showMetrics = false;
    if (mode === 'on') {
      pill = '<span class="pill pill--on"><i class="live-dot live-dot--pulse"></i>На связи</span>';
      title = 'Всё работает';
      sub = esc(model);
      line = termLine(r);
      showMetrics = true;
    } else if (mode === 'expired') {
      pill = `<span class="pill pill--warn">${ic('clock')}Подписка закончилась</span>`;
      title = 'Зарубежные сервисы не открываются';
      sub = tx(`${model} на связи, российские сайты работают`);
      cta = renewBtn('btn btn-primary rhero-btn');
    } else if (mode === 'svcoff') {
      pill = `<span class="pill pill--off">${ic('power')}Доступ выключен</span>`;
      title = 'Зарубежные сервисы не открываются';
      sub = tx(`${model} на связи. Включите доступ — это несколько секунд`);
      const busy = !!(n && n.busy);
      cta = `<button type="button" class="btn btn-primary rhero-btn" data-r="service-on"${busy || (n && n.st !== 'ok') ? ' disabled' : ''}>${busy ? btnBusy('Включаем…') : `${ic('power')}<span>Включить</span>`}</button>`;
    } else if (mode === 'off') {
      title = 'Роутер молчит';
      sub = esc(model);
      foot = 'seen';
    } else if (mode === 'boot') {
      title = 'Роутер перезагружается';
      sub = typo('Интернет дома появится сам примерно через 2 минуты');
      foot = '';
    } else if (mode === 'wait') {
      title = 'Ждём, когда роутер выйдет на связь';
      sub = typo('Включите его в розетку и подключите кабель провайдера — дальше он настроится сам.');
      foot = 'recheck';
    } else {
      title = 'Роутер на связи, подписка включается';
      sub = typo('Обычно это занимает несколько минут. Обновите экран чуть позже.');
      foot = 'recheck';
      showMetrics = !!polled;
    }
    const more = foot === 'upd' ? details(r, !showMetrics) : '';
    const refresh = `<button type="button" class="icon-btn icon-btn--sm${loading ? ' is-spinning' : ''}" data-r="refresh" aria-label="Обновить состояние">${ic('refresh')}</button>`;
    let footHTML = '';
    if (foot === 'recheck') {
      footHTML = `<div class="rhero-cta"><button type="button" class="btn btn-ghost btn-sm" data-r="recheck">${loading ? btnBusy('Проверяем…') : `${ic('refresh')}<span>Проверить ещё раз</span>`}</button></div>`;
    } else if (foot === 'seen') {
      // Время — один раз: и «последний раз на связи», и «показания 21 ч назад» говорили одно и то же
      footHTML = `<div class="rhero-foot"><span class="rhero-upd">${polled ? esc('Последние данные — ' + seenAt(polled)) : 'Показаний пока нет'}</span>${refresh}</div>`;
    } else if (foot === 'upd') {
      footHTML = `<div class="rhero-foot">
          ${more ? `<button type="button" class="rhero-more-btn" data-r="more" aria-expanded="${!!R.more}" aria-controls="rh-more"><span>Подробнее</span>${ic('chev-down')}</button>` : ''}
          <span class="rhero-upd">${polled ? esc('Обновлено ' + ago(polled)) : 'Показаний пока нет'}</span>
          ${refresh}
        </div>`;
    }
    let notice = '';
    if (isUpdating(r) && mode !== 'boot') {
      notice = `<p class="rhero-note">${ic('download')}<span>${typo('Обновление запущено — роутер сам перезагрузится через несколько минут.')}</span></p>`;
    } else if (isUnsure(r) && mode !== 'boot') {
      notice = `<p class="rhero-note">${ic('clock')}<span>${typo(R.unsure[did(r)].kind === 'update'
        ? 'Ответ на обновление не пришёл — оно могло запуститься. Роутер тогда сам перезагрузится через несколько минут.'
        : 'Ответ на перезагрузку не пришёл — роутер мог уже перезагружаться. Проверьте связь через пару минут.')}</span></p>`;
    }
    return `
      <section class="rhero rhero--${mode}${R.more ? ' is-more' : ''}${foot ? '' : ' rhero--bare'}" data-mode="${mode}" aria-labelledby="rh-t">
        <div class="rhero-stage" aria-hidden="true">
          <span class="rhero-wave"></span><span class="rhero-wave rhero-wave--late"></span>
          <div class="rhero-art">${T.routerArt(T.shapeFor(r.model))}</div>
        </div>
        <div class="rhero-id">
          ${pill}
          <h1 class="rhero-title" id="rh-t">${esc(title)}</h1>
          ${sub ? `<p class="rhero-sub">${sub}</p>` : ''}
          ${line}
        </div>
        ${cta ? `<div class="rhero-act">${cta}</div>` : ''}
        ${notice}
        ${showMetrics ? metrics(r) : ''}
        ${more}
        ${footHTML}
      </section>`;
  }

  // Герой зависит и от блока «Доступ» (выключен ли доступ), и от листа «Кто в сети» (счётчик):
  // перерисовываем его отдельно, и только когда вердикт сменился — иначе огни начинали бы бег заново
  function renderHero(force) {
    const box = $('.rhero', view);
    const r = cur();
    if (!box || !r || isGone(r) || !r.activated) return;
    if (force || box.dataset.mode !== heroMode(r)) box.outerHTML = heroBlock(r);
  }

  function offlineHints() {
    const sup = support();
    return `
      <section class="rblock">
        <h2 class="rlabel">Что проверить</h2>
        <ul class="hints">
          <li>${ic('plug', 'hints-ic')}<div><b>Питание</b><span>${typo('Роутер включён в розетку, огоньки на корпусе горят.')}</span></div></li>
          <li>${ic('cable', 'hints-ic')}<div><b>Кабель провайдера</b><span>${typo('Вставлен в порт WAN до щелчка. Проверьте, есть ли интернет у провайдера.')}</span></div></li>
          <li>${ic('power', 'hints-ic')}<div><b>Перезагрузка по питанию</b><span>${typo('Выньте блок питания на 10 секунд и вставьте обратно. Через пару минут роутер выйдет на связь.')}</span></div></li>
        </ul>
        <div class="hints-act">
          <button type="button" class="btn btn-ghost" data-r="recheck">${R.state === 'loading' ? btnBusy('Проверяем…') : `${ic('refresh')}<span>Я проверил — обновить</span>`}</button>
          ${sup ? `<p class="hints-more">Не помогло? <button type="button" class="link-btn link-btn--inline" data-r="support">Напишите в поддержку</button></p>` : ''}
        </div>
      </section>`;
  }

  // Срок на этом экране — из панели (router.until): он про этот роутер. Клиентский срок из /renew
  // берём только для полосы, и только если он совпадает с роутерным — иначе полоса врала бы.
  function subsBlock(r) {
    const t = termOf(r);
    const until = t.until;
    const head = '<h2 class="rlabel">Подписка</h2>';
    // Нажатие при viaSupport() ведёт в чат поддержки, а не в лист — кнопка так и подписана.
    // Длинная подпись в строку со сроком не влезает, поэтому такая кнопка — во всю ширину под ней
    const bySupport = viaSupport();
    const inlineBtn = (primary) => (bySupport ? ''
      : `<button type="button" class="btn ${primary ? 'btn-primary' : 'btn-ghost'} btn-sm scard2-btn" data-r="renew">Продлить</button>`);
    const wideBtn = (primary) => (bySupport ? renewBtn(`btn ${primary ? 'btn-primary' : 'btn-ghost'} btn-sm scard2-wide`) : '');
    if (!until) {
      return `<section class="rblock" id="r-subs">${head}
        <div class="scard2">
          <div class="scard2-row">
            <span class="scard2-main"><b>Срок уточняется</b><span>${typo('Не получили срок от сервера — роутер при этом работает. Загляните чуть позже.')}</span></span>
            ${inlineBtn(false)}
          </div>
          ${wideBtn(false)}
        </div></section>`;
    }
    if (t.st === 'expired') {
      // Кнопка уже в герое (когда он на связи) — вторая такая же под ней была бы лишней
      const main = heroMode(r) !== 'expired';
      return `<section class="rblock" id="r-subs">${head}
        <div class="scard2 is-bad">
          <div class="scard2-row">
            <span class="scard2-ic">${ic('clock')}</span>
            <span class="scard2-main"><b>Подписка закончилась ${esc(nb(dayMonth(until)))}</b><span>${typo(bySupport
              ? 'Напишите нам — пришлём ссылку на оплату.'
              : 'Продлите — зарубежные сервисы заработают через пару минут. Российские сайты работают и так.')}</span></span>
          </div>
          ${main ? renewBtn('btn btn-primary scard2-wide') : ''}
        </div></section>`;
    }
    const left = t.left;
    const soon = t.st === 'soon';
    let bar = '';
    const rs = R.renew && R.renew.data && R.renew.data.subscription;
    const since = rs && parseDate(rs.since), rUntil = rs && parseDate(rs.until);
    if (since && rUntil && Math.abs(rUntil.getTime() - until.getTime()) < 36 * 3600000 && until > since) {
      const pct = Math.max(2, Math.min(100, ((until.getTime() - Date.now()) / (until.getTime() - since.getTime())) * 100));
      bar = `<div class="sbar" role="img" aria-label="Осталось ${Math.round(pct)}% срока"><i style="width:${pct.toFixed(1)}%"></i></div>`;
    }
    const leftText = left <= 0 ? 'последний день' : `осталось ${left} ${plural(left, 'день', 'дня', 'дней')}`;
    return `<section class="rblock" id="r-subs">${head}
      <div class="scard2${soon ? ' is-warn' : ''}">
        <div class="scard2-row">
          <span class="scard2-main"><b>до ${esc(dayMonth(until))}</b><span class="scard2-left">${esc(leftText)}</span></span>
          ${inlineBtn(soon)}
        </div>
        ${bar}
        ${wideBtn(soon)}
      </div></section>`;
  }

  function actionsBlock(r) {
    // Подпись неактивной плитки — когда она заработает, а не «после перезагрузки» у самой перезагрузки
    const lock = (x) => (x.ssh ? lockOf(r, x.act) : null);
    // Плитками — четыре частых действия; редкое и рискованное — тихими строками ниже
    const tiles = [
      { act: 'wifi', icon: 'wifi', t: 'Wi‑Fi', s: 'Пароль и сети', ssh: true },
      { act: 'devices', icon: 'users', t: 'Кто в сети', s: 'Устройства дома', ssh: true },
      { act: 'site', icon: 'search', t: 'Проверить сайт', s: 'Если не открывается' },
      { act: 'reboot', icon: 'power', t: 'Перезагрузить', s: 'Если что-то зависло', ssh: true }
    ];
    const panel = safeUrl(R.data && R.data.panel_url) || safeUrl((C.router || {}).panelUrl);
    const rows = [
      { act: 'update', icon: 'download', t: 'Обновить прошивку', s: 'Если вышла новая версия', ssh: true },
      panel ? { act: 'panel', icon: 'panel', t: 'Панель роутера', s: 'Откроется из домашнего Wi‑Fi' } : null,
      { act: 'guide', icon: 'plug', t: 'Как подключить', s: 'Пошаговая инструкция' },
      support() ? { act: 'support', icon: 'chat', t: 'Поддержка', s: 'Ответит живой человек' } : null
    ].filter(Boolean);
    const attrs = (l) => (l ? ' aria-disabled="true" data-off="1"' : '');
    return `
      <section class="rblock">
        <h2 class="rlabel">Управление</h2>
        <div class="tiles">
          ${tiles.map((x) => {
            const l = lock(x);
            return `<button type="button" class="tile${l ? ' is-off' : ''}" data-r="${x.act}"${attrs(l)}>
              <span class="tile-ic">${ic(x.icon)}</span>
              <b class="tile-t">${tx(x.t)}</b>
              <span class="tile-s">${esc(l ? l.label : x.s)}</span>
            </button>`;
          }).join('')}
        </div>
        <div class="rlist">
          ${rows.map((x) => {
            const l = lock(x);
            return `<button type="button" class="rrow${l ? ' is-off' : ''}" data-r="${x.act}"${attrs(l)}>
              ${ic(x.icon, 'rrow-ic')}
              <span class="rrow-body"><b>${tx(x.t)}</b><span>${esc(l ? l.label : x.s)}</span></span>
              ${ic('chev-right', 'rrow-chev')}
            </button>`;
          }).join('')}
        </div>
      </section>`;
  }

  function footer(r) {
    if (!r.mac) return '';
    return `
      <div class="rfoot">
        <span>${esc(r.model || 'Роутер')} · MAC <span class="mono">${esc(r.mac)}</span></span>
        <button type="button" class="copy" data-copy="${esc(r.mac)}" data-copy-what="MAC" aria-label="Скопировать MAC-адрес">${ic('copy')}</button>
      </div>`;
  }

  /* ───────────── Экраны ───────────── */

  function activeScreen(r) {
    const mode = heroMode(r);
    return `
      ${heroBlock(r)}
      ${mode === 'off' ? offlineHints() : ''}
      ${subsBlock(r)}
      ${accessBlock(r)}
      ${actionsBlock(r)}
      ${footer(r)}`;
  }

  function waitingScreen(r) {
    return `
      ${heroBlock(r)}
      ${r.online ? '' : `
      <section class="rblock rblock--guide">
        <h2 class="rlabel">Как подключить</h2>
        ${T.guideHTML({ support: false })}
      </section>`}
      ${support() ? T.linkRow(support(), 'chat', r.online ? 'Подписка долго не включается?' : 'Не выходит на связь?', 'Напишите — разберёмся вместе') : ''}
      ${footer(r)}`;
  }

  function goneScreen(r) {
    const blocked = r.status === 'blocked';
    const sup = support();
    return `
      <section class="gone" role="alert">
        <span class="gone-ic">${ic(blocked ? 'lock' : 'alert')}</span>
        <h1 class="gone-title">${blocked ? 'Роутер заблокирован' : 'Роутер отвязан от вашего аккаунта'}</h1>
        <p class="gone-text">${typo(blocked
          ? 'Управление им сейчас недоступно. Чтобы узнать причину и что делать дальше, напишите в поддержку.'
          : 'Управлять им из приложения больше нельзя. Если это ошибка — напишите в поддержку, разберёмся.')}</p>
        <p class="gone-id">${esc(r.model || 'Роутер')} · MAC <span class="mono">${esc(r.mac || '')}</span></p>
        ${sup ? T.tgButton(sup, 'Написать в поддержку') : ''}
      </section>`;
  }

  const STAGES = ['Оплачен', 'Собирается', 'В пути', 'У вас'];
  const STAGE_OF = { paid: 0, packing: 1, shipped: 2, delivered: 3, activated: 3, done: 3 };
  const ORDER_TEXT = {
    new: ['Заказ ждёт оплаты', 'Оплатить его можно в боте — там же, где оформляли.'],
    awaiting_payment: ['Заказ ждёт оплаты', 'Оплатить его можно в боте — там же, где оформляли.'],
    paid: ['Заказ оплачен', 'Скоро настроим роутер и отправим. Трек-номер придёт в бот.'],
    packing: ['Собираем заказ', 'Настраиваем роутер и упаковываем. Трек-номер придёт в бот.'],
    shipped: ['Роутер едет к вам', 'Следите за посылкой по трек-номеру.'],
    delivered: ['Посылка доставлена', 'Включите роутер — он выйдет на связь, и здесь появится управление.'],
    activated: ['Роутер у вас', 'Включите роутер — он выйдет на связь, и здесь появится управление.'],
    done: ['Роутер у вас', 'Включите роутер — он выйдет на связь, и здесь появится управление.'],
    cancelled: ['Заказ отменён', 'Если это ошибка — напишите в поддержку.'],
    refunded: ['Деньги вернули', 'Если остались вопросы — напишите в поддержку.']
  };

  function orderScreen(o) {
    const st = String(o.status || '');
    const [title, text] = ORDER_TEXT[st] || [String(o.status_title || 'Заказ'), ''];
    const stage = STAGE_OF[st];
    const dead = st === 'cancelled' || st === 'refunded';
    const bot = T.botLink('');
    const items = Array.isArray(o.items) ? o.items.map((x) => x && x.title).filter(Boolean) : [];
    const track = typeof o.tracking_number === 'string' ? o.tracking_number.trim() : '';
    const bar = stage != null || st === 'paid' ? `
      <ol class="stages" style="--k:${stage}">
        ${STAGES.map((s, i) => `<li class="stage${i < stage ? ' is-done' : ''}${i === stage ? ' is-now' : ''}"><i></i><span>${esc(s)}</span></li>`).join('')}
      </ol>` : '';
    let delivery = '';
    if (!dead && o.delivery_state === 'awaiting_payment') {
      delivery = `<div class="oline oline--warn">${ic('move')}<span>${typo('Доставку можно оплатить в боте')}${o.delivery_price && T.toNum(o.delivery_price) > 0 ? ` — ${esc(money(o.delivery_price))}` : ''}</span></div>
        ${T.tgButton(bot, 'Оплатить доставку в боте', 'btn btn-primary btn-sm')}`;
    } else if (!dead && (o.delivery_state === 'not_quoted' || o.awaiting_quote)) {
      delivery = `<div class="oline">${ic('move')}<span>${typo('Стоимость доставки посчитаем по вашему городу и пришлём в бот.')}</span></div>`;
    }
    const payOrder = !dead && o.payable && (st === 'new' || st === 'awaiting_payment') ? T.tgButton(bot, 'Оплатить в боте', 'btn btn-primary btn-sm') : '';
    return `
      <section class="order${dead ? ' is-dead' : ''}" aria-labelledby="ord-t">
        <div class="order-top">
          <span class="order-ic">${ic('box')}</span>
          <span class="order-num"><span class="eyebrow">Заказ</span><b>${esc(o.number || '')}</b></span>
          <span class="pill ${dead ? 'pill--off' : 'pill--info'}">${esc(o.status_title || '')}</span>
        </div>
        <h1 class="order-title" id="ord-t">${esc(title)}</h1>
        ${text ? `<p class="order-text">${typo(text)}</p>` : ''}
        ${dead ? '' : bar}
        ${items.length ? `<p class="order-items">${items.map(esc).join(' · ')}</p>` : ''}
        ${track && !dead ? `
        <div class="kv order-track">
          <div class="kv-row">
            <span class="kv-k">Трек-номер</span>
            <span class="kv-v">${mono(track)}</span>
            <button type="button" class="copy" data-copy="${esc(track)}" data-copy-what="Трек-номер" aria-label="Скопировать трек-номер">${ic('copy')}</button>
          </div>
        </div>` : ''}
        ${o.delivery_summary && !dead ? `<p class="order-addr">${ic('move')}<span>${esc(o.delivery_summary)}</span></p>` : ''}
        ${delivery}
        ${payOrder}
        ${dead ? `<a class="btn btn-primary btn-sm" href="#models" data-impact><span>Выбрать роутер</span>${ic('arrow-right')}</a>` : ''}
      </section>

      ${dead ? '' : `
      <section class="rblock">
        <div class="acc wait-acc">
          <button type="button" class="acc-btn" id="wait-b" aria-expanded="false" aria-controls="wait-p" data-acc>
            <span class="wait-ic">${ic('plug')}</span>
            <span class="acc-title">Пока ждёте: как подключить<span class="wait-sub">${typo('Пять шагов — займёт минут десять')}</span></span>
            ${ic('chev-down', 'acc-chev')}
          </button>
          <div class="acc-body" id="wait-p" role="region" aria-labelledby="wait-b">
            <div class="acc-inner"><div class="wait-pad">${T.guideHTML({ collapsed: true, support: false })}</div></div>
          </div>
        </div>
      </section>`}
      ${support() ? T.linkRow(support(), 'chat', 'Вопрос по заказу?', 'Ответит живой человек в Telegram') : ''}`;
  }

  function emptyScreen() {
    return `
      <section class="empty">
        <div class="empty-art" aria-hidden="true">${T.routerArt('tower')}</div>
        <h1 class="empty-title">Здесь появится ваш роутер</h1>
        <p class="empty-text">${typo('Когда он приедет и выйдет на связь, здесь будут его состояние, Wi‑Fi, подписка и управление.')}</p>
        <div class="empty-actions">
          <a class="btn btn-primary" href="#models" data-impact><span>Выбрать роутер</span>${ic('arrow-right')}</a>
          <a class="btn btn-ghost" href="#setup" data-impact>Уже есть роутер? Как подключить</a>
          <button type="button" class="link-btn" data-r="demo">Как это выглядит у владельца</button>
        </div>
      </section>`;
  }

  function outsideScreen() {
    const bot = T.botLink('');
    return `
      <section class="empty empty--tg">
        <div class="empty-art" aria-hidden="true">${T.routerArt('tower')}</div>
        <h1 class="empty-title">Откройте в Telegram, чтобы управлять роутером</h1>
        <p class="empty-text">${typo('Управление работает внутри приложения в Telegram: так мы точно знаем, что роутер ваш.')}</p>
        <div class="empty-actions">
          <button type="button" class="btn btn-primary" data-r="demo" data-impact>${ic('router')}<span>Посмотреть пример</span></button>
          ${T.tgButton(bot, 'Открыть в Telegram', 'btn btn-ghost')}
        </div>
      </section>
      <section class="sec" aria-labelledby="h-connect">
        ${T.secHead('h-connect', 'Как подключить', 'Роутер приезжает настроенным — осталось пять простых шагов.')}
        ${T.guideHTML()}
      </section>`;
  }

  function guideScreen() {
    const n = (C.setup || []).length;
    return `
      <nav class="subnav" aria-label="Назад"><a class="back-link" href="#router" data-impact>${ic('chev-left')}<span>Роутер</span></a></nav>
      <header class="page-head page-head--sub">
        <h1 class="page-title">Подключение</h1>
        <p class="page-lead">${typo(`${n} ${plural(n, 'шаг', 'шага', 'шагов')}, и роутер заработает. Отмечайте сделанное — прогресс сохранится.`)}</p>
      </header>
      ${T.guideHTML()}`;
  }

  function errorScreen(e) {
    const close = T.inTg && T.tg && typeof T.tg.close === 'function'
      ? '<button type="button" class="btn btn-ghost btn-sm" data-r="close-app">Закрыть приложение</button>' : '';
    if (e.status === 401) {
      return `<section class="gone"><span class="gone-ic">${ic('lock')}</span>
        <h1 class="gone-title">Вход устарел</h1>
        <p class="gone-text">${typo('Закройте и откройте приложение заново — из бота или кнопкой в меню.')}</p>${close}</section>`;
    }
    if (e.status === 403) {
      return `<section class="gone"><span class="gone-ic">${ic('lock')}</span>
        <h1 class="gone-title">Пока не для всех</h1>
        <p class="gone-text">${tx(e.message)}</p></section>`;
    }
    if (e.status === 404) {
      // GET /router на 404 отвечает только тогда, когда приложение выключено на сервере
      return `<section class="gone gone--calm"><span class="gone-ic">${ic('clock')}</span>
        <h1 class="gone-title">Приложение сейчас недоступно</h1>
        <p class="gone-text">${typo('Мы его настраиваем. Загляните чуть позже — всё, что нужно, пока есть в боте.')}</p></section>`;
    }
    return T.failCard(e, 'data-r="retry"', 'Не получилось загрузить роутер');
  }

  function skeletonScreen() {
    return `
      <section class="rhero rhero--skel" aria-busy="true" aria-label="Загружаем роутер">
        <div class="rhero-stage"><div class="rhero-art">${T.routerArt('tower')}</div></div>
        <div class="rhero-id">${T.skel('skel-pill')}${T.skel('skel-title')}${T.skel('skel-line w40')}</div>
        <div class="rmetrics rmetrics--skel">${T.skel('skel-cell')}${T.skel('skel-cell')}${T.skel('skel-cell')}${T.skel('skel-cell')}</div>
      </section>
      <div class="tiles tiles--skel" aria-hidden="true">${T.skel('skel-tile')}${T.skel('skel-tile')}${T.skel('skel-tile')}${T.skel('skel-tile')}</div>`;
  }

  function demoBanner() {
    return `
      <div class="demo-bar" role="note">
        <span class="demo-bar-ic">${ic('info')}</span>
        <span class="demo-bar-t"><b>Пример.</b> ${T.S.auth
          ? typo('Так выглядит экран владельца роутера: данные вымышленные, команды никуда не уходят.')
          : typo('Откройте приложение в Telegram, чтобы управлять своим роутером.')}</span>
        <button type="button" class="demo-bar-x" data-r="demo-exit" aria-label="Закрыть пример">${ic('close')}</button>
      </div>`;
  }

  function mainScreen() {
    const d = R.data || {};
    const r = d.router;
    if (!r) return d.order ? orderScreen(d.order) : emptyScreen();
    let body;
    if (isGone(r)) body = goneScreen(r);
    else if (!r.activated) body = waitingScreen(r);
    else body = activeScreen(r);
    return chips() + `<div class="rmain${R.switching ? ' is-busy' : ''}">${body}</div>`;
  }

  function render() {
    if (R.sub === 'guide') { view.innerHTML = guideScreen(); return; }
    let html;
    if (!T.S.auth && !R.demo) html = outsideScreen();
    else if (!R.data && (R.state === 'loading' || R.state === 'idle')) html = skeletonScreen();
    else if (!R.data && R.err) html = errorScreen(R.err);
    else html = mainScreen();
    view.innerHTML = (R.demo ? demoBanner() : '') + html;
  }

  /* ───────────── Ошибка чтения в листе ───────────── */

  // Заголовок — по причине: «Роутер не ответил» над «Слишком часто…», над отказом самого роутера
  // или над 404 «сиротского» роутера сбивал бы с толку
  function failNote(res, err) {
    const code = res ? res.error : '';
    if (err && err.status === 404) return { title: 'Недоступно для этого роутера', text: API.actionError(err), support: true };
    if (code === 'too_often') return { title: 'Много запросов подряд', text: API.reason(res) };
    if (code === 'offline') return { title: 'Роутер не на связи', text: API.reason(res) };
    if (code === 'unreachable') return { title: 'Роутер не ответил', text: 'Попробуйте ещё раз через минуту.' };
    if (err && (err.kind === 'slow' || err.kind === 'timeout')) return { title: 'Роутер отвечает долго', text: 'Попробуйте ещё раз через минуту.' };
    return { title: 'Не получилось', text: err ? API.actionError(err) : API.reason(res) };
  }

  // «Ещё раз» при 404 бесполезен — там ведём в поддержку
  function failHTML(f) {
    const sup = support();
    const btn = f.support
      ? (sup ? T.tgButton(sup, 'Написать в поддержку', 'btn btn-ghost btn-sm note-btn') : '')
      : `<button type="button" class="btn btn-ghost btn-sm note-btn" data-s="reload">${ic('refresh')}<span>Ещё раз</span></button>`;
    return `<div class="note-card note-card--quiet" role="alert"><span class="note-ic">${ic('alert')}</span>
      <div class="note-body"><b>${esc(f.title)}</b><p>${esc(f.text)}</p>${btn}</div></div>`;
  }

  /* ───────────── Wi‑Fi ───────────── */

  // То же правило, что на сервере (core/services/router_wifi.py): решает сервер, здесь — подсказка заранее
  const PW_RE = /^[A-Za-z0-9!#$%&()*+,\-./:;<=>?@[\]^_{|}~]*$/;
  function pwCheck(v) {
    if (!v) return { ok: false, tone: '', score: 0, msg: 'Латинские буквы, цифры и знаки — от 8 до 63 символов.' };
    if (!PW_RE.test(v)) return { ok: false, tone: 'bad', score: 0, msg: 'Только латинские буквы, цифры и знаки — без пробелов, кавычек и кириллицы.' };
    if (v.length < 8) { const n = 8 - v.length; return { ok: false, tone: 'bad', score: 0, msg: `Ещё ${n} ${plural(n, 'символ', 'символа', 'символов')}.` }; }
    if (v.length > 63) return { ok: false, tone: 'bad', score: 0, msg: 'Слишком длинный: не больше 63 символов.' };
    if (new Set(v.split('')).size < 3) return { ok: false, tone: 'bad', score: 1, msg: 'Слишком простой — такие подбирают первыми. Добавьте букв или знаков.' };
    const kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter((re) => re.test(v)).length;
    const score = Math.min(4, (v.length >= 12 ? 2 : 1) + (kinds >= 3 ? 2 : kinds >= 2 ? 1 : 0));
    const words = ['', 'Слабый — добавьте длины или знаков', 'Сойдёт', 'Хороший', 'Надёжный'];
    return { ok: true, tone: score <= 1 ? 'bad' : score === 2 ? 'warn' : 'ok', score, msg: words[score] };
  }

  // Одна домашняя сеть приходит двумя записями (2,4 и 5 ГГц) с разными именами, но одним паролем —
  // закрытые сети склеиваем по паролю, открытые показываем отдельно
  function groupNets(list) {
    const groups = [];
    asList(list).forEach((n) => {
      const open = !!n.open;
      const key = open ? 'open:' + n.ssid : 'pw:' + String(n.password || '');
      let g = groups.find((x) => x.key === key);
      if (!g) { g = { key, open, password: open ? '' : String(n.password || ''), nets: [] }; groups.push(g); }
      g.nets.push({ ssid: String(n.ssid || ''), band: String(n.band || '') });
    });
    return groups;
  }

  function openWifi() {
    const r = cur();
    const id = did(r);
    if (!id) return;
    const st = { phase: 'loading', nets: [], err: null, shown: {}, form: false, pw: '', check: '', saving: false, confirm: false, done: '' };
    const sh = T.openSheet({ title: 'Wi‑Fi', cls: 'sheet--tall', render(body) { body.addEventListener('click', onClick); body.addEventListener('input', onInput); body.addEventListener('submit', (e) => e.preventDefault()); draw(); fetchNets(); } });

    async function fetchNets() {
      st.phase = 'loading';
      st.err = null;
      draw();
      try {
        const res = await API.ssh(id, `/router/wifi?device_id=${id}`);
        if (res.ok) { st.nets = asList(res.networks); st.phase = 'ok'; }
        else { st.err = failNote(res); st.phase = 'error'; }
      } catch (e) {
        st.err = failNote(null, e);
        st.phase = 'error';
      }
      if (!sh.closed) draw();
    }

    function netsHTML() {
      const groups = groupNets(st.nets);
      if (!groups.length) return `<p class="empty-line">${typo('Роутер не прислал ни одной сети.')}</p>`;
      return groups.map((g, gi) => `
        <div class="wcard${g.open ? ' is-open' : ''}">
          <ul class="wnets">
            ${g.nets.map((n) => `<li>${ic('wifi')}<b>${n.ssid ? esc(n.ssid) : 'Без имени'}</b>${n.band ? `<span>${esc(n.band)}</span>` : ''}</li>`).join('')}
          </ul>
          ${g.open ? `<p class="wopen">${ic('info')}<span>Сеть без пароля</span></p>` : `
          <div class="wpass">
            <span class="wpass-k">Пароль</span>
            <span class="wpass-v">${st.shown[gi] ? mono(g.password) : '<span class="wdots" aria-label="Пароль скрыт">••••••••</span>'}</span>
            <button type="button" class="copy" data-s="eye" data-g="${gi}" aria-label="${st.shown[gi] ? 'Скрыть пароль' : 'Показать пароль'}" aria-pressed="${!!st.shown[gi]}">${ic(st.shown[gi] ? 'eye-off' : 'eye')}</button>
            <button type="button" class="copy" data-copy="${esc(g.password)}" data-copy-what="Пароль" aria-label="Скопировать пароль">${ic('copy')}</button>
          </div>`}
        </div>`).join('');
    }

    function formHTML() {
      const c = pwCheck(st.pw);
      if (st.confirm) {
        return `
          <div class="wform">
            <div class="ask ask--inline">
              <span class="ask-ic ask-ic--warn">${ic('wifi')}</span>
              <p class="ask-text">${typo('Все устройства дома отключатся от Wi‑Fi — подключите их заново с новым паролем. Этот телефон тоже отключится, если он в домашнем Wi‑Fi. Скопируйте пароль заранее.')}</p>
            </div>
            <div class="kv"><div class="kv-row">
              <span class="kv-k">Новый пароль</span><span class="kv-v">${mono(st.pw)}</span>
              <button type="button" class="copy" data-copy="${esc(st.pw)}" data-copy-what="Пароль" aria-label="Скопировать новый пароль">${ic('copy')}</button>
            </div></div>
            ${st.check ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(st.check)}</span></p>` : ''}
            <div class="sheet-actions">
              <button type="button" class="btn btn-primary" data-s="save"${st.saving ? ' disabled' : ''}>${st.saving ? btnBusy('Меняем пароль…') : `${ic('key')}<span>Сменить пароль</span>`}</button>
              <button type="button" class="btn btn-ghost" data-s="back"${st.saving ? ' disabled' : ''}>Назад</button>
            </div>
          </div>`;
      }
      return `
        <form class="wform" novalidate>
          <label class="field-label" for="w-pw">Новый пароль</label>
          <input class="field field--mono" id="w-pw" type="text" inputmode="text" maxlength="63" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="от 8 символов" value="${esc(st.pw)}" autofocus>
          <div class="meter meter--${c.tone || 'none'}" data-score="${c.score}" aria-hidden="true"><i></i><i></i><i></i><i></i></div>
          <p class="field-hint field-hint--${st.check ? 'bad' : (c.tone || 'none')}" id="w-hint" aria-live="polite">${esc(st.check || c.msg)}</p>
          <div class="sheet-actions">
            <button type="button" class="btn btn-primary" data-s="next"${c.ok && !st.saving ? '' : ' disabled'}>${st.saving ? btnBusy('Проверяем…') : '<span>Дальше</span>'}</button>
            <button type="button" class="btn btn-ghost" data-s="cancel">Отмена</button>
          </div>
        </form>`;
    }

    function draw() {
      let html = '';
      if (st.phase === 'loading') {
        html = `<div class="sheet-wait">${T.spinner()}<span>Спрашиваем роутер…</span></div>
          <div class="wcard wcard--skel">${T.skel('skel-line w60')}${T.skel('skel-line w40')}${T.skel('skel-line w80')}</div>`;
      } else if (st.phase === 'error') {
        html = failHTML(st.err);
      } else if (st.phase === 'slow') {
        html = `<div class="note-card" role="alert"><span class="note-ic">${ic('clock')}</span>
          <div class="note-body"><b>Роутер отвечает долго</b><p>${typo('Пароль мог уже смениться. Проверьте Wi‑Fi через минуту — и обновите список сетей.')}</p>
          <button type="button" class="btn btn-ghost btn-sm note-btn" data-s="reload">${ic('refresh')}<span>Обновить</span></button></div></div>`;
      } else {
        const closed = st.nets.some((n) => !n.open);
        // На шаге подтверждения сети свёрнуты: рядом со старым паролем новый легко спутать
        const confirming = st.form && st.confirm;
        let tail = '';
        if (closed && st.form) tail = formHTML();
        else if (closed && st.done) {
          // Новый пароль сразу открыт и под рукой: его вводить на телевизоре, искать «глаз» незачем
          tail = `<button type="button" class="btn btn-primary wcopy" data-copy="${esc(st.done)}" data-copy-what="Пароль">${ic('copy')}<span>Скопировать новый пароль</span></button>
            <button type="button" class="btn btn-ghost wchange" data-s="form">${ic('key')}<span>Сменить ещё раз</span></button>`;
        } else if (closed) {
          tail = `<button type="button" class="btn btn-ghost wchange" data-s="form">${ic('key')}<span>Сменить пароль</span></button>
            <p class="sheet-foot">${typo('После смены все устройства дома отключатся от Wi‑Fi — подключите их заново с новым паролем.')}</p>`;
        }
        html = `
          ${st.done ? `<div class="note-card note-card--ok" role="status"><span class="note-ic">${ic('check')}</span><div class="note-body"><b>Пароль сменён</b><p>Новый: ${mono(st.done)}${typo(' — введите его на всех устройствах.')}</p></div></div>` : ''}
          ${confirming ? '' : netsHTML()}
          ${tail}`;
      }
      sh.body.innerHTML = html;
      const input = $('#w-pw', sh.body);
      if (input && document.activeElement !== input) {
        try { input.focus({ preventScroll: true }); input.setSelectionRange(st.pw.length, st.pw.length); } catch (e) { /* без фокуса */ }
      }
    }

    // Поле не перерисовываем на каждую букву — иначе на телефоне прыгает клавиатура
    function onInput(e) {
      if (e.target.id !== 'w-pw') return;
      st.pw = e.target.value;
      st.check = '';
      const c = pwCheck(st.pw);
      const meter = $('.meter', sh.body);
      meter.className = `meter meter--${c.tone || 'none'}`;
      meter.dataset.score = String(c.score);
      const hint = $('#w-hint', sh.body);
      hint.className = `field-hint field-hint--${c.tone || 'none'}`;
      hint.textContent = c.msg;
      $('[data-s="next"]', sh.body).disabled = !c.ok;
    }

    async function onClick(e) {
      const b = e.target.closest('[data-s]');
      if (!b || b.disabled) return;
      const a = b.dataset.s;
      if (a === 'reload') { st.done = ''; fetchNets(); return; }
      if (a === 'eye') { const g = Number(b.dataset.g); st.shown[g] = !st.shown[g]; draw(); return; }
      // Старый пароль прячем: пока вводят новый, открытыми на экране должен быть только он
      if (a === 'form') { st.form = true; st.done = ''; st.pw = ''; st.check = ''; st.shown = {}; draw(); return; }
      if (a === 'cancel') { st.form = false; st.confirm = false; draw(); return; }
      if (a === 'back') { st.confirm = false; draw(); return; }
      if (a === 'next') {
        // Сначала спрашиваем сервер, годится ли пароль: это не тратит попытки и не трогает роутер
        if (!pwCheck(st.pw).ok) return;
        st.saving = true;
        draw();
        try {
          const res = await API.request('/router/wifi', { body: { device_id: id, password: st.pw, check_only: true } });
          if (res.ok) st.confirm = true; else st.check = API.reason(res);
        } catch (ex) {
          st.check = API.actionError(ex);
        }
        st.saving = false;
        if (!sh.closed) draw();
        return;
      }
      if (a === 'save') {
        st.saving = true;
        st.check = '';
        draw();
        try {
          // Две сессии на роутере подряд (чтение + запись): ждём дольше обычного
          const res = await API.ssh(id, '/router/wifi', { body: { device_id: id, password: st.pw }, timeout: 65000 });
          if (res.ok) {
            // Сети с новым паролем приходят в ответе — не перечитываем и не тратим попытку из общих 30 в час
            if (Array.isArray(res.networks)) st.nets = asList(res.networks);
            st.form = false; st.confirm = false; st.done = st.pw;
            const gi = groupNets(st.nets).findIndex((g) => !g.open);
            st.shown = gi >= 0 ? { [gi]: true } : {};
            T.haptic('success');
            T.toast('Пароль Wi‑Fi сменён');
          } else {
            st.check = API.reason(res);
            T.haptic('error');
          }
        } catch (ex) {
          T.haptic('warning');
          if (ex.kind === 'slow' || ex.kind === 'timeout' || ex.kind === 'network') { st.phase = 'slow'; st.form = false; st.confirm = false; }
          else st.check = API.actionError(ex);
        }
        st.saving = false;
        if (!sh.closed) draw();
      }
    }
  }

  /* ───────────── Кто в сети ───────────── */

  const KIND_ICON = { phone: 'phone', computer: 'laptop', tv: 'tv' };

  function openDevices() {
    const r = cur();
    const id = did(r);
    if (!id) return;
    const st = { phase: 'loading', list: [], active: 0, err: null, open: -1 };
    const sh = T.openSheet({ title: 'Кто в сети', cls: 'sheet--tall', render(body) { body.addEventListener('click', onClick); draw(); fetchList(); } });

    async function fetchList() {
      st.phase = 'loading';
      draw();
      try {
        const res = await API.ssh(id, `/router/devices?device_id=${id}`);
        if (res.ok) {
          st.list = asList(res.devices);
          st.active = typeof res.active === 'number' ? res.active : st.list.filter((x) => x.active).length;
          st.phase = 'ok';
          st.open = -1;
          // Счётчик на герое — из этого же свежего ответа: иначе там «9 устройств», а здесь «4»
          const r0 = cur();
          if (r0 && did(r0) === id) {
            r0.clients = st.active;
            renderHero(true);
            if (!R.demo) T.emit('router', summary().data);
          }
        } else { st.err = failNote(res); st.phase = 'error'; }
      } catch (e) {
        st.err = failNote(null, e);
        st.phase = 'error';
      }
      if (!sh.closed) draw();
    }

    // Имя устройство сообщает роутеру само — гость в Wi‑Fi пришлёт что угодно, поэтому только esc().
    // В строке — имя и как подключено; IP и MAC нужны редко (для поддержки) — по нажатию, с копированием
    const row = (x) => {
      const i = st.list.indexOf(x);
      const how = x.active && x.wifi === true ? 'Wi‑Fi' : x.active && x.wifi === false ? 'Кабель' : '';
      const open = st.open === i;
      const more = [x.ip ? ['IP', String(x.ip), 'IP-адрес'] : null, x.mac ? ['MAC', String(x.mac), 'MAC-адрес'] : null].filter(Boolean);
      return `<li class="drow${x.active ? ' is-on' : ''}${open ? ' is-open' : ''}">
        <button type="button" class="drow-btn" data-s="dev" data-i="${i}" aria-expanded="${open}"${more.length ? '' : ' disabled'}>
          <span class="drow-ic">${ic(KIND_ICON[x.kind] || 'device')}</span>
          <span class="drow-body">
            <b class="${x.name ? '' : 'is-noname'}">${x.name ? esc(x.name) : 'Без имени'}</b>
            ${how ? `<span>${how}</span>` : ''}
          </span>
          ${more.length ? ic('chev-down', 'drow-chev') : ''}
        </button>
        ${open ? `<div class="drow-more">${more.map(([k, v, what]) => `
          <div class="kv-row"><span class="kv-k">${k}</span><span class="kv-v">${mono(v)}</span>
            <button type="button" class="copy" data-copy="${esc(v)}" data-copy-what="${what}" aria-label="Скопировать ${what}">${ic('copy')}</button></div>`).join('')}
        </div>` : ''}
      </li>`;
    };

    function draw() {
      let html;
      if (st.phase === 'loading') {
        html = `<div class="sheet-wait">${T.spinner()}<span>Спрашиваем роутер…</span></div>
          <ul class="dlist dlist--skel">${[0, 1, 2].map(() => `<li class="drow">${T.skel('skel-dot')}${T.skel('skel-line w60')}</li>`).join('')}</ul>`;
      } else if (st.phase === 'error') {
        html = failHTML(st.err);
      } else if (!st.list.length) {
        html = `<div class="note-card note-card--quiet"><span class="note-ic">${ic('users')}</span>
          <div class="note-body"><b>Никого не видно</b><p>${typo('Роутер сейчас не видит подключённых устройств. Обновите через минуту.')}</p>
          <button type="button" class="btn btn-ghost btn-sm note-btn" data-s="reload">${ic('refresh')}<span>Обновить</span></button></div></div>`;
      } else {
        const on = st.list.filter((x) => x.active), off = st.list.filter((x) => !x.active);
        html = `
          <div class="dcount"><b>${esc(String(st.active))}</b><span>${plural(st.active, 'устройство', 'устройства', 'устройств')} сейчас в сети</span></div>
          ${on.length ? `${off.length ? '<h3 class="rlabel">Сейчас в сети</h3>' : ''}<ul class="dlist">${on.map(row).join('')}</ul>` : ''}
          ${off.length ? `<h3 class="rlabel">Были недавно</h3><ul class="dlist">${off.map(row).join('')}</ul>` : ''}
          <p class="sheet-foot">${typo('Имена устройства сообщают роутеру сами. Видите незнакомое — смените пароль Wi‑Fi.')}</p>
          <div class="sheet-actions sheet-actions--row">
            <button type="button" class="btn btn-ghost btn-sm" data-s="wifi">${ic('key')}<span>Пароль Wi‑Fi</span></button>
            <button type="button" class="btn btn-ghost btn-sm" data-s="reload">${ic('refresh')}<span>Обновить</span></button>
          </div>`;
      }
      sh.body.innerHTML = html;
    }

    function onClick(e) {
      const b = e.target.closest('[data-s]');
      if (!b) return;
      if (b.dataset.s === 'reload') fetchList();
      else if (b.dataset.s === 'wifi') openWifi();
      else if (b.dataset.s === 'dev') {
        const i = Number(b.dataset.i);
        st.open = st.open === i ? -1 : i;
        draw();
        const again = $(`[data-s="dev"][data-i="${i}"]`, sh.body);
        if (again) again.focus({ preventScroll: true });
      }
    }
  }

  /* ───────────── Не открывается сайт ───────────── */

  // Вердикты и тексты — из старого приложения; {site} подставляется моноширинным текстом
  const VERDICT = {
    covered: {
      tone: 'ok', icon: 'shield', title: 'Этот сайт уже открывается через Titan',
      text: () => 'Значит, дело не в списках. Обычно помогает перезагрузка роутера или другая страна подключения.',
      tip: 'Ещё помогает режим инкогнито в браузере.',
      actions: ['reboot', 'server', 'anyway']
    },
    direct: {
      tone: 'info', icon: 'globe', title: 'Сайта нет в наших списках',
      text: (s) => `${s} сейчас идёт напрямую. Если он закрыт для России, его нужно добавить — передадим специалисту, обычно это занимает не больше дня.`,
      actions: ['request']
    },
    local: {
      tone: 'info', icon: 'info', title: 'Это российский сайт',
      text: (s) => `${s} всегда идёт напрямую, мимо защищённого канала. Если он не открывается — скорее всего, сбой у самого сайта. Проверьте с мобильного интернета: открывается только там — передайте нам, разберёмся.`,
      actions: ['request']
    },
    unknown: {
      tone: 'info', icon: 'info', title: 'Проверим вручную',
      text: (s) => `Свериться со списками прямо сейчас не вышло. Передадим ${s} специалисту — он проверит и напишет вам.`,
      actions: ['request']
    },
    router_offline: {
      tone: 'bad', icon: 'alert', title: 'Роутер не на связи',
      text: () => 'Дело не в сайте: роутер сейчас не выходит на связь. Проверьте, что он включён в розетку и интернет-кабель на месте.',
      actions: []
    },
    no_subscription: {
      tone: 'warn', icon: 'clock', title: 'Подписка закончилась',
      text: () => 'Поэтому зарубежные сайты сейчас и не открываются. Продлите — доступ включится через пару минут, настраивать ничего не нужно.',
      actions: ['renew']
    },
    service_off: {
      tone: 'warn', icon: 'power', title: 'Доступ выключен',
      text: (s) => `На роутере выключен доступ к зарубежным ресурсам — поэтому ${s} и не открывается. Включите его — это займёт несколько секунд.`,
      actions: ['enable']
    }
  };
  const ASKABLE = ['covered', 'direct', 'local', 'unknown'];

  function openSite() {
    const r = cur();
    const id = did(r);
    if (!id) return;
    const st = { site: '', busy: '', res: null, err: '', bad: false, ask: false, sent: null, enabled: false };
    const sh = T.openSheet({ title: 'Не открывается сайт', cls: 'sheet--tall', render(body) {
      body.addEventListener('click', onClick);
      body.addEventListener('input', (e) => { if (e.target.id === 'site-in') { st.site = e.target.value; if (st.bad) { st.bad = false; e.target.classList.remove('is-bad'); } } });
      body.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target.id === 'site-in') { e.preventDefault(); check(); } });
      draw();
    } });

    const siteChip = (s) => mono(s);

    function verdictHTML() {
      if (st.sent) {
        const s = siteChip(st.sent.site);
        return `<div class="verdict verdict--ok" role="status">
          <span class="verdict-ic">${ic('check')}</span>
          <h3>${st.sent.created ? 'Передали специалисту' : 'Уже у специалиста'}</h3>
          <p>${typo(st.sent.created ? `Как только разберёмся с ${s}, напишем вам в бот. Обычно это занимает не больше дня.` : `${s} уже ждёт ответа специалиста — напишем в бот, как только разберёмся.`)}</p>
        </div>`;
      }
      if (st.enabled) {
        return `<div class="verdict verdict--ok" role="status">
          <span class="verdict-ic">${ic('check')}</span>
          <h3>Доступ включён</h3>
          <p>${typo(`Подождите несколько секунд и откройте ${siteChip(st.res.site || st.site)} снова.`)}</p>
        </div>`;
      }
      const res = st.res;
      if (!res) return '';
      const site = String(res.site || res.value || st.site);
      const s = siteChip(site);
      if (res.requested && ASKABLE.indexOf(res.verdict) >= 0) {
        return `<div class="verdict verdict--info" role="status">
          <span class="verdict-ic">${ic('clock')}</span>
          <h3>Уже у специалиста</h3>
          <p>${typo(`${s} уже ждёт ответа — напишем в бот, как только разберёмся.`)}</p>
        </div>`;
      }
      const v = VERDICT[res.verdict] || VERDICT.unknown;
      const acts = v.actions.map((a) => {
        if (a === 'reboot') return `<button type="button" class="btn btn-ghost btn-sm" data-s="reboot">${ic('power')}<span>Перезагрузить роутер</span></button>`;
        if (a === 'server') {
          const n = R.nodes[id];
          return n && n.st === 'ok' && n.enabled && n.list.length > 1 ? `<button type="button" class="btn btn-ghost btn-sm" data-s="server">${ic('globe')}<span>Выбрать другую страну</span></button>` : '';
        }
        if (a === 'anyway') return '';
        if (a === 'renew') return `<button type="button" class="btn btn-primary btn-sm" data-s="renew">${ic('clock')}<span>Продлить подписку</span></button>`;
        if (a === 'enable') return `<button type="button" class="btn btn-primary btn-sm" data-s="enable"${st.busy ? ' disabled' : ''}>${st.busy === 'enable' ? btnBusy('Включаем…') : `${ic('power')}<span>Включить доступ</span>`}</button>`;
        return '';
      }).join('');
      const askForm = (v.actions.indexOf('request') >= 0 || st.ask) ? `
        <div class="ask-form">
          <label class="field-label" for="site-note">Комментарий для специалиста <span>— необязательно</span></label>
          <textarea class="field" id="site-note" rows="2" maxlength="500" placeholder="Например: не грузится видео"></textarea>
          <button type="button" class="btn btn-primary btn-sm" data-s="request"${st.busy ? ' disabled' : ''}>${st.busy === 'request' ? btnBusy('Передаём…') : `${ic('plane')}<span>Передать специалисту</span>`}</button>
        </div>` : '';
      return `<div class="verdict verdict--${v.tone}" role="status">
        <span class="verdict-ic">${ic(v.icon)}</span>
        <h3>${esc(v.title)}</h3>
        <p>${typo(v.text(s))}</p>
        ${acts ? `<div class="verdict-actions">${acts}</div>` : ''}
        ${v.tip ? `<p class="verdict-tip">${ic('info')}<span>${typo(v.tip)}</span></p>` : ''}
        ${v.actions.indexOf('anyway') >= 0 && !st.ask ? '<button type="button" class="link-btn verdict-more" data-s="anyway">Всё равно не работает</button>' : ''}
        ${askForm}
      </div>`;
    }

    function draw() {
      const checking = st.busy === 'check';
      const asked = !checking && (st.res || st.sent);
      // После ответа поле и «Проверить» сворачиваются в строку: главной кнопкой остаётся действие вердикта
      const top = asked ? `
        <div class="site-chip">
          ${ic('search', 'site-chip-ic')}
          <span class="site-chip-v">${mono(st.sent ? st.sent.site : String(st.res.site || st.res.value || st.site))}</span>
          <button type="button" class="btn btn-ghost btn-sm" data-s="edit"${st.busy ? ' disabled' : ''}>${st.sent ? 'Другой сайт' : 'Изменить'}</button>
        </div>
        ${st.err ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(st.err)}</span></p>` : ''}` : `
        <p class="sheet-lead">${typo('Вставьте адрес сайта — проверим, что с ним, и подскажем, что делать.')}</p>
        <div class="search">
          ${ic('search', 'search-ic')}
          <input class="field search-in${st.bad ? ' is-bad' : ''}" id="site-in" type="url" inputmode="url" maxlength="300" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Адрес сайта или ссылка целиком" value="${esc(st.site)}" aria-label="Адрес сайта" autofocus>
        </div>
        ${st.err ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(st.err)}</span></p>` : ''}
        <button type="button" class="btn btn-primary" data-s="check"${st.busy ? ' disabled' : ''}>${checking ? btnBusy('Проверяем…') : `${ic('search')}<span>Проверить</span>`}</button>`;
      sh.body.innerHTML = `${top}
        ${checking ? `<div class="sheet-wait sheet-wait--card">${T.spinner()}<span>${typo('Сверяемся со списками и спрашиваем роутер. Это до пятнадцати секунд.')}</span></div>` : verdictHTML()}`;
    }

    async function check() {
      const site = st.site.trim();
      if (!site) {
        st.bad = true;
        T.haptic('error');
        draw();
        const input = $('#site-in', sh.body);
        if (input) input.focus();
        return;
      }
      st.busy = 'check'; st.err = ''; st.res = null; st.sent = null; st.ask = false; st.enabled = false;
      draw();
      try {
        // Проверка читает переключатель с роутера (до 12 с) — тоже по очереди с прочими командами
        const res = await API.ssh(id, '/router/site-check', { body: { device_id: id, site } });
        if (res.ok) {
          st.res = res;
          const v = VERDICT[res.verdict] || VERDICT.unknown;
          T.haptic(v.tone === 'bad' ? 'error' : v.tone === 'warn' ? 'warning' : 'success');
        } else {
          st.err = API.reason(res);
          st.bad = res.error === 'bad_site';
          T.haptic('error');
        }
      } catch (e) {
        st.err = API.actionError(e);
        T.haptic('error');
      }
      st.busy = '';
      if (!sh.closed) draw();
    }

    async function request() {
      const res0 = st.res || {};
      const site = String(res0.value || st.site).trim();
      const noteEl = $('#site-note', sh.body);
      const note = noteEl ? noteEl.value.replace(/\s+/g, ' ').trim().slice(0, 500) : '';
      st.busy = 'request';
      draw();
      try {
        const body = { device_id: id, site };
        if (note) body.note = note;
        const res = await API.request('/router/site-request', { body });
        if (res.ok) { st.sent = { created: !!res.created, site: String(res.site || site) }; T.haptic('success'); }
        else { st.err = API.reason(res); T.haptic('error'); }
      } catch (e) {
        st.err = API.actionError(e);
        T.haptic('error');
      }
      st.busy = '';
      if (!sh.closed) draw();
    }

    function onClick(e) {
      const b = e.target.closest('[data-s]');
      if (!b || b.disabled) return;
      const a = b.dataset.s;
      if (a === 'check') check();
      else if (a === 'request') request();
      else if (a === 'anyway') { st.ask = true; draw(); const t = $('#site-note', sh.body); if (t) t.focus(); }
      else if (a === 'edit') {
        // «Изменить» — поправить этот адрес; «Другой сайт» (запрос уже передан) — с чистого поля
        if (st.sent) st.site = '';
        st.res = null; st.sent = null; st.err = ''; st.ask = false; st.enabled = false;
        draw();
        const i = $('#site-in', sh.body);
        if (i) { i.focus(); try { i.setSelectionRange(i.value.length, i.value.length); } catch (ex) { /* type=url не умеет выделение */ } }
      }
      else if (a === 'reboot') openCommand('reboot');
      else if (a === 'server') openNodes();
      else if (a === 'renew') openRenew();
      else if (a === 'enable') {
        st.busy = 'enable';
        draw();
        // Если блок «Доступ» ещё не прочитан, включаем напрямую: ответ сервера всё равно вернёт состояние
        const guessed = !R.nodes[id] || R.nodes[id].st !== 'ok';
        if (guessed) R.nodes[id] = { st: 'ok', enabled: false, current: '', list: [] };
        setService(true, (ok) => {
          st.busy = '';
          if (ok) st.enabled = true; else st.err = (R.nodes[id] && R.nodes[id].msg) || 'Не получилось включить доступ.';
          // Не включилось — не оставляем в блоке «Доступ» выдуманное «Выключен»: состояние мы так и не прочитали
          if (!ok && guessed && R.nodes[id] && R.nodes[id].st === 'ok') { R.nodes[id] = { st: 'na', at: Date.now() }; renderAccess(); }
          if (!sh.closed) draw();
        });
      }
    }
  }

  /* ───────────── Перезагрузка и обновление ───────────── */

  // Перечитать экран, когда роутер должен вернуться: один раз, без опроса. Пока идёт переключение
  // на другой роутер, не трогаем: новый запрос отбросил бы ответ выбранного (loadSeq), и экран вернулся бы
  function rereadLater(key, id, ms, done) {
    clearTimeout(R.timers[key + id]);
    R.timers[key + id] = setTimeout(() => {
      done();
      if (!R.switching && R.want === id) load(id, { silent: true, quiet: true });
    }, ms);
  }

  function openCommand(kind) {
    const r = cur();
    const id = did(r);
    if (!id) return;
    // Сюда ведут и плитки, и вердикт проверки сайта — блокировку проверяем здесь, а не только на плитке
    const lock = lockOf(r, kind);
    if (lock) { T.haptic('warning'); T.toast(lock.toast, false); return; }
    const reboot = kind === 'reboot';
    let phase = 'ask', err = '';
    const sh = T.openSheet({
      title: reboot ? 'Перезагрузка' : 'Обновление прошивки',
      render(body) { body.addEventListener('click', onClick); draw(); }
    });
    function draw() {
      if (phase === 'done') {
        sh.body.innerHTML = `
          <div class="ask">
            <span class="ask-ic ask-ic--ok">${ic('check')}</span>
            <h3 class="ask-title">${reboot ? 'Роутер перезагружается' : 'Обновление запущено'}</h3>
            <p class="ask-text">${typo(reboot
              ? 'Команда ушла. Роутер вернётся на связь примерно через 2 минуты — интернет дома появится сам.'
              : 'Если есть новая версия, роутер поставит её за несколько минут и сам перезагрузится. Интернет ненадолго пропадёт.')}</p>
          </div>
          <div class="sheet-actions"><button type="button" class="btn btn-primary" data-sheet-close>Хорошо</button></div>`;
        return;
      }
      if (phase === 'unknown') {
        // Кнопки команды здесь нет: повтор в один тап — вторая перезагрузка или второе обновление
        sh.body.innerHTML = `
          <div class="ask">
            <span class="ask-ic ask-ic--warn">${ic('clock')}</span>
            <h3 class="ask-title">Роутер отвечает долго</h3>
            <p class="ask-text">${typo(reboot
              ? 'Команда могла дойти — тогда роутер уже перезагружается и через пару минут вернётся сам. Не повторяйте её сразу: сначала проверьте связь.'
              : 'Команда могла дойти — тогда обновление уже ставится, и роутер сам перезагрузится. Не запускайте его ещё раз: проверьте роутер через несколько минут.')}</p>
          </div>
          <div class="sheet-actions">
            <button type="button" class="btn btn-primary" data-s="check">${ic('refresh')}<span>Проверить связь</span></button>
            <button type="button" class="btn btn-ghost" data-sheet-close>Закрыть</button>
          </div>`;
        return;
      }
      const sending = phase === 'send';
      sh.body.innerHTML = `
        <div class="ask">
          <span class="ask-ic">${ic(reboot ? 'power' : 'download')}</span>
          <h3 class="ask-title">${reboot ? 'Перезагрузить роутер?' : 'Обновить прошивку?'}</h3>
          <p class="ask-text">${typo(reboot
            ? 'Интернет дома пропадёт примерно на 2 минуты. Потом роутер сам выйдет на связь — настраивать ничего не нужно.'
            : 'Роутер проверит, есть ли новая версия, и поставит её. Это займёт несколько минут, потом он сам перезагрузится — интернет ненадолго пропадёт.')}</p>
        </div>
        ${err ? `<p class="aline aline--warn" role="alert">${ic('info')}<span>${esc(err)}</span></p>` : ''}
        <div class="sheet-actions">
          <button type="button" class="btn btn-primary" data-s="go"${sending ? ' disabled' : ''}>${sending ? btnBusy('Отправляем…') : `${ic(reboot ? 'power' : 'download')}<span>${reboot ? 'Перезагрузить' : 'Обновить'}</span>`}</button>
          <button type="button" class="btn btn-ghost" data-sheet-close${sending ? ' disabled' : ''}>Отмена</button>
        </div>`;
    }
    async function onClick(e) {
      if (e.target.closest('[data-s="check"]')) {
        // Проверка — это чтение экрана (GET /router), не повтор команды
        sh.close();
        if (R.state === 'loading' || R.switching) return;
        R.recheck = 'cmd';
        load(R.want, { silent: true });
        return;
      }
      const b = e.target.closest('[data-s="go"]');
      if (!b || b.disabled) return;
      phase = 'send';
      err = '';
      draw();
      try {
        const res = await API.ssh(id, reboot ? '/router/reboot' : '/router/update', { body: { device_id: id } });
        if (res.ok) {
          phase = 'done';
          T.haptic('success');
          delete R.unsure[id];
          if (reboot) {
            R.reboot[id] = Date.now();
            R.nodes[id] = null;
            rereadLater('reboot', id, REBOOT_MS, () => { delete R.reboot[id]; });
          } else {
            R.update[id] = Date.now();
            rereadLater('update', id, UPDATE_MS, () => { delete R.update[id]; });
          }
          render();
        } else {
          phase = 'ask';
          err = API.reason(res);
          T.haptic('error');
        }
      } catch (ex) {
        if (ex.kind === 'slow' || ex.kind === 'timeout') {
          // Ответ не дошёл — команда могла уйти. Сами не повторяем и человеку повтор вслепую не даём:
          // обе команды придерживаем, пока роутер должен был бы вернуться, а потом перечитываем экран
          phase = 'unknown';
          R.unsure[id] = { kind, at: Date.now() };
          rereadLater('unsure', id, reboot ? REBOOT_MS : UPDATE_MS, () => { delete R.unsure[id]; });
          render();
        } else {
          phase = 'ask';
          err = API.actionError(ex);
        }
        T.haptic('error');
      }
      if (!sh.closed) draw();
    }
  }

  /* ───────────── Панель роутера ───────────── */

  function openPanel() {
    const url = safeUrl(R.data && R.data.panel_url) || safeUrl((C.router || {}).panelUrl);
    if (!url) return;
    const host = url.replace(/^https?:\/\//i, '').replace(/\/$/, '');
    const rf = C.router || {};
    T.openSheet({
      title: 'Панель роутера',
      render(body) {
        body.innerHTML = `
          <div class="ask">
            <span class="ask-ic">${ic('panel')}</span>
            <p class="ask-text">${typo('Панель откроется только из домашнего Wi‑Fi: этот адрес есть лишь в вашей сети. Из мобильного интернета она не откроется.')}</p>
          </div>
          <div class="kv">
            <div class="kv-row">
              <span class="kv-k">Адрес</span>
              <span class="kv-v">${mono(host)}</span>
              <button type="button" class="copy" data-copy="${esc(url)}" data-copy-what="Адрес" aria-label="Скопировать адрес панели">${ic('copy')}</button>
            </div>
            ${rf.panelLogin ? `<div class="kv-row"><span class="kv-k">Вход</span><span class="kv-v">${mono(rf.panelLogin)}<span class="kv-sep">/</span>${mono(rf.panelPassword || '')}</span></div>` : ''}
          </div>
          <p class="sheet-foot">${typo('Логин и пароль — заводские, если вы их не меняли.')}</p>
          <div class="sheet-actions">
            <a class="btn btn-primary" href="${esc(url)}" target="_blank" rel="noopener" data-local data-impact>${ic('external')}<span>Открыть панель</span></a>
          </div>`;
      }
    });
  }

  /* ───────────── Продление ───────────── */

  // Как сервер (core/dates.add_period): месяцы календарные, в UTC, день обрезается до конца месяца —
  // 31 декабря + 2 мес. = 28 февраля. setUTCMonth перескочил бы на 3 марта, и обещание разошлось бы с оплатой
  const addTerm = (from, months, extra) => {
    const m = Number(months) || 0;
    const y = from.getUTCFullYear(), mi = from.getUTCMonth() + m;
    const last = new Date(Date.UTC(y, mi + 1, 0)).getUTCDate();
    const d = new Date(from.getTime());
    d.setUTCFullYear(y, mi, Math.min(from.getUTCDate(), last));
    d.setUTCDate(d.getUTCDate() + (Number(extra) || 0));
    return d;
  };
  const termText = (p) => {
    const m = Number(p.months) || 0, x = Number(p.extra_days) || 0;
    const parts = [];
    if (m) parts.push(`${m} мес.`);
    if (x) parts.push(`${x} дн.`);
    return parts.join(' + ');
  };
  // Подпись под сроком: не повторяем число, если оно уже есть в названии («3 месяца» / «3 мес.»),
  // и не пишем «+30 дн.», если оператор сам написал «Месяц в подарок»
  function planNote(p) {
    const m = Number(p.months) || 0, x = Number(p.extra_days) || 0;
    const per = T.toNum(p.price_per_month);
    const desc = String(p.description || '').trim();
    const parts = [];
    if (!m || String(p.title || '').indexOf(String(m)) < 0) parts.push(termText(p));
    else if (x && !desc) parts.push(`+${x} дн. в подарок`);
    if (m > 1 && per > 0) parts.push(`${money(Math.round(per))} в месяц`);
    if (desc) parts.push(desc);
    return parts.filter(Boolean).join(' · ');
  }

  let renewCtl = null;

  function openRenew() {
    const st = { phase: 'loading', data: null, err: null, plan: null, payErr: '', payMore: '', paying: false, payUrl: '', before: 0, paidUntil: null };
    const sh = T.openSheet({
      title: 'Продление подписки',
      cls: 'sheet--tall',
      render(body) { body.addEventListener('click', onClick); draw(); fetchRenew(); },
      onClose() { if (renewCtl && renewCtl.sh === sh) renewCtl = null; }
    });
    renewCtl = { sh, st, recheck };

    async function fetchRenew() {
      st.phase = 'loading';
      draw();
      try {
        st.data = await API.request('/renew');
        R.renew = { at: Date.now(), data: st.data };
        const plans = Array.isArray(st.data.plans) ? st.data.plans : [];
        if (!plans.find((p) => p.id === st.plan)) st.plan = (plans.find((p) => p.is_default) || plans[0] || {}).id;
        st.phase = 'ready';
      } catch (e) {
        st.err = e;
        st.phase = 'error';
      }
      if (!sh.closed) draw();
    }

    function bestId(plans) {
      // «Выгоднее всего» — только если у одного срока однозначно самая низкая цена за день
      const per = plans.map((p) => ({ id: p.id, v: T.toNum(p.price) / Math.max(1, (Number(p.months) || 0) * 30 + (Number(p.extra_days) || 0)) }));
      const min = Math.min.apply(null, per.map((x) => x.v));
      const hits = per.filter((x) => Math.abs(x.v - min) < 1e-9);
      return plans.length > 1 && hits.length === 1 ? hits[0].id : null;
    }

    function readyHTML() {
      const d = st.data || {};
      const sub = d.subscription || {};
      const plans = Array.isArray(d.plans) ? d.plans : [];
      // router_available — это и любой заказ, даже отменённый (К11): «истёкшая подписка» — только у того,
      // у кого роутер есть, иначе продлевать нечего
      const hasRouter = !!cur() || T.hasRouter();
      const until = parseDate(sub.until);
      const live = (sub.status === 'active' || sub.status === 'grace') && until;
      const sup = support();
      const bot = T.botLink('renew');

      if (!d.has_client || (!sub.status && !hasRouter)) {
        const orders = T.S.home && Array.isArray(T.S.home.orders) ? T.S.home.orders : [];
        if (orders.some((o) => o && ['cancelled', 'refunded'].indexOf(String(o.status)) < 0)) {
          return `<div class="note-card note-card--quiet"><span class="note-ic">${ic('box')}</span>
            <div class="note-body"><b>Продлевать пока нечего</b><p>${typo('Подписка начнётся, когда роутер из вашего заказа приедет и выйдет на связь.')}</p></div></div>`;
        }
        return `<div class="note-card note-card--quiet"><span class="note-ic">${ic('box')}</span>
          <div class="note-body"><b>Продлевать пока нечего</b><p>${typo('Подписка появится вместе с роутером: выберите модель и срок — и оформите заказ в Telegram.')}</p>
          <a class="btn btn-primary btn-sm note-btn" href="#models" data-impact><span>Выбрать роутер</span>${ic('arrow-right')}</a></div></div>`;
      }
      if (sub.status === 'pending') {
        return `<div class="note-card note-card--quiet"><span class="note-ic">${ic('clock')}</span>
          <div class="note-body"><b>Срок ещё не идёт</b><p>${typo('Он начнётся, когда роутер выйдет на связь. Продлить можно будет после этого — дни доставки не сгорают.')}</p></div></div>`;
      }
      if (!sub.status && hasRouter) {
        // Истёкшую подписку ручка продления не берёт («Подписки нет…») — ведём туда, где её продлят
        return `<div class="note-card"><span class="note-ic">${ic('clock')}</span>
          <div class="note-body"><b>Подписка закончилась</b><p>${typo('Истёкшую подписку продлеваем через поддержку. Напишите нам — пришлём ссылку на оплату.')}</p>
          <div class="note-btns">${T.tgButton(sup, 'Написать в поддержку', 'btn btn-primary btn-sm')}${T.tgButton(bot, 'Продлить в боте', 'btn btn-ghost btn-sm')}</div></div></div>`;
      }
      if (!plans.length) {
        return `<div class="note-card note-card--quiet"><span class="note-ic">${ic('info')}</span>
          <div class="note-body"><b>Сроков нет</b><p>${typo('Продление сейчас недоступно. Загляните позже или напишите в поддержку.')}</p></div></div>`;
      }
      const best = bestId(plans);
      const plan = plans.find((p) => p.id === st.plan) || plans[0];
      // Первые полчаса после конца сервер ещё отдаёт active с left −1: срок уже не «до», а «закончился»
      const ended = !!live && until.getTime() <= Date.now();
      const base = live && !ended ? until : new Date();
      const next = addTerm(base, plan.months, plan.extra_days);
      const left = typeof sub.left === 'number' ? sub.left : (until ? daysLeft(until) : null);
      const many = routers().length > 1;
      // Подписка клиента — другого роутера (срок не совпадает с панельным): оплата продлит её, а не открытый.
      // Если открытый уже истёк, это главное, что нужно знать до оплаты, — говорим сверху и на самой кнопке
      const r = cur();
      const other = !!(r && live && otherSub(R.data, sub));
      const mine = other ? termOf(r) : null;
      const lost = other && mine.st === 'expired';
      const name = r ? `«${r.model || 'Роутер'}»` : '';
      const otherNote = lost ? `
        <div class="note-card rother" role="note"><span class="note-ic">${ic('alert')}</span>
          <div class="note-body"><b>Оплата продлит другой роутер</b>
          <p>${tx(`У ${name} подписка закончилась ${dayMonth(mine.until)}. Продление добавится к подписке до ${dayMonth(until)} — она у другого вашего роутера. ${sup ? 'Чтобы продлить этот, напишите в поддержку.' : 'Чтобы продлить этот, напишите в бот, из которого открыли приложение.'}`)}</p>
          ${sup ? T.tgButton(sup, 'Написать в поддержку', 'btn btn-primary btn-sm note-btn') : ''}</div></div>` : '';
      let manyNote = '';
      if (other && !lost) manyNote = `<p class="rnext rnext--warn">${ic('info')}<span>${tx(`Продление добавится к подписке до ${dayMonth(until)} — она у другого вашего роутера. Срок ${name} (до ${dayMonth(mine.until)}) не изменится.`)}</span></p>`;
      else if (many && !lost) manyNote = `<p class="rnext rnext--muted">${ic('info')}<span>${typo('Продление добавится к подписке с самым дальним сроком.')}</span></p>`;
      return `
        ${otherNote}
        ${live ? `<div class="rnow"><span class="rnow-k">${ended ? 'Закончилась' : 'Сейчас'}</span><b>${ended ? '' : 'до '}${esc(dayMonth(until))}</b>${!ended && left != null && left >= 0 ? `<span>${left === 0 ? 'последний день' : `осталось ${left} ${plural(left, 'день', 'дня', 'дней')}`}</span>` : ''}</div>` : ''}
        <div class="plans" role="radiogroup" aria-label="Срок продления">
          ${plans.map((p) => {
            const on = p.id === plan.id;
            const old = T.toNum(p.old_price);
            const tag = p.id === best ? 'выгоднее всего' : (p.is_default ? 'рекомендуем' : '');
            return `<button type="button" class="plan${on ? ' is-on' : ''}" role="radio" aria-checked="${on}" data-plan-id="${esc(p.id)}"${st.paying ? ' disabled' : ''}>
              <span class="plan-radio" aria-hidden="true"></span>
              <span class="plan-body">
                <b>${esc(p.title || termText(p))}${tag ? `<span class="plan-tag">${esc(tag)}</span>` : ''}</b>
                ${planNote(p) ? `<span>${esc(planNote(p))}</span>` : ''}
              </span>
              <span class="plan-price">${old > T.toNum(p.price) ? `<s>${esc(money(old))}</s>` : ''}<b>${esc(money(p.price))}</b></span>
            </button>`;
          }).join('')}
        </div>
        <p class="rnext">${ic('clock')}<span>${typo('Будет действовать до ' + dayMonth(next))}</span></p>
        ${manyNote}
        ${st.payErr ? `<div class="pay-err" role="alert"><b>${esc(st.payErr)}</b>${st.payMore ? `<span>${esc(st.payMore)}</span>` : ''}</div>` : ''}
        <button type="button" class="btn ${lost ? 'btn-ghost' : 'btn-primary'} pay-btn" data-s="pay"${st.paying ? ' disabled' : ''}>${st.paying ? btnBusy('Готовим счёт…') : `${ic('card')}<span>Оплатить ${esc(money(plan.price))}${lost ? ' за другой роутер' : ''}</span>`}</button>
        <p class="sheet-foot">${typo((live && !ended ? `Оплаченные дни прибавятся к ${dayMonth(until)} — то, что осталось, не сгорает. ` : 'Доступ включится сразу после оплаты. ') + 'Платёж разовый, без автосписаний.')}</p>`;
    }

    function draw() {
      let html;
      if (st.phase === 'loading') {
        html = `<div class="plans plans--skel" aria-busy="true">${T.skel('skel-plan')}${T.skel('skel-plan')}${T.skel('skel-plan')}</div>`;
      } else if (st.phase === 'error') {
        html = T.failCard(st.err, 'data-s="reload"', 'Не получилось загрузить сроки');
      } else if (st.phase === 'waiting') {
        html = `<div class="note-card" role="status"><span class="note-ic">${T.spinner()}</span>
          <div class="note-body"><b>Ждём подтверждения оплаты</b>
          <p>${typo('Оплатите на странице платёжной системы и вернитесь сюда. Обычно подтверждение приходит за пару минут.')}</p>
          <div class="note-btns">
            <button type="button" class="btn btn-primary btn-sm" data-s="recheck">${st.paying ? btnBusy('Проверяем…') : `${ic('refresh')}<span>Обновить</span>`}</button>
            <button type="button" class="btn btn-ghost btn-sm" data-s="reopen">${ic('external')}<span>Открыть оплату</span></button>
          </div></div></div>`;
      } else if (st.phase === 'paid') {
        html = `<div class="ask">
          <span class="ask-ic ask-ic--ok">${ic('check')}</span>
          <h3 class="ask-title">Оплата прошла</h3>
          <p class="ask-text">${typo('Подписка до ' + dayMonth(st.paidUntil).replace(/\.?$/, '.') + ' Спасибо, что вы с нами!')}</p>
        </div>
        <div class="sheet-actions"><button type="button" class="btn btn-primary" data-sheet-close>Готово</button></div>`;
      } else {
        html = readyHTML();
      }
      sh.body.innerHTML = html;
    }

    const untilOf = (d) => { const u = d && d.subscription && parseDate(d.subscription.until); return u ? u.getTime() : 0; };

    async function pay() {
      const plan = (st.data.plans || []).find((p) => p.id === st.plan);
      if (!plan) return;
      st.paying = true;
      st.payErr = '';
      st.payMore = '';
      draw();
      try {
        const res = await API.request('/renew', { body: { plan_id: plan.id } });
        const url = res.ok ? safeUrl(res.pay_url) : '';
        if (url) {
          st.payUrl = url;
          st.before = untilOf(st.data);
          st.phase = 'waiting';
          T.openExternal(url);
        } else {
          // Ошибка продления — уже готовый русский текст; техническую причину провайдера — мелко
          const text = res.ok ? 'Не получилось создать счёт. Попробуйте ещё раз.' : String(res.error || 'Не получилось создать счёт.');
          const m = /^(Оплата сейчас недоступна):\s*(.+)$/.exec(text);
          st.payErr = m ? m[1] + '.' : text;
          st.payMore = m ? m[2] : '';
          T.haptic('error');
        }
      } catch (e) {
        st.payErr = e.message;
        T.haptic('error');
      }
      st.paying = false;
      if (!sh.closed) draw();
    }

    // Вернулись из платёжки: перечитываем срок; сдвинулся — оплата прошла
    async function recheck() {
      if (st.phase !== 'waiting' || st.paying) return;
      st.paying = true;
      draw();
      try {
        const d = await API.request('/renew');
        st.data = d;
        R.renew = { at: Date.now(), data: d };
        const after = untilOf(d);
        // Срок роутера на экране тоже перечитываем: он из панели и сдвигается вместе с оплатой
        if (R.want && !R.demo) load(R.want, { silent: true, quiet: true });
        if (after && after > st.before + 3600000) {
          st.phase = 'paid';
          st.paidUntil = new Date(after);
          T.haptic('success');
        }
      } catch (e) { /* остаёмся в ожидании, человек нажмёт «Обновить» ещё раз */ }
      st.paying = false;
      if (!sh.closed) draw();
    }

    function onClick(e) {
      const pb = e.target.closest('[data-plan-id]');
      if (pb && !pb.disabled) {
        const p = (st.data.plans || []).find((x) => String(x.id) === pb.dataset.planId);
        if (p && p.id !== st.plan) { st.plan = p.id; T.haptic('select'); draw(); }
        return;
      }
      const b = e.target.closest('[data-s]');
      if (!b || b.disabled) return;
      const a = b.dataset.s;
      if (a === 'reload') fetchRenew();
      else if (a === 'pay') pay();
      else if (a === 'recheck') recheck();
      else if (a === 'reopen' && st.payUrl) T.openExternal(st.payUrl);
    }
  }

  /* ───────────── Пример без сервера ───────────── */

  // Флаг страны собираем из кода: в примере, как и у настоящего роутера, это данные, а не значок
  const flag = (cc) => String.fromCodePoint(...cc.split('').map((c) => 0x1F1E6 + c.charCodeAt(0) - 65));

  function demoData() {
    const now = Date.now();
    const iso = (ms) => new Date(ms).toISOString();
    const D = {
      routers: [
        { id: 57, mac: 'A4:2B:B0:7C:19:E3', model: 'Роутер Pro', online: true, activated: true },
        { id: 31, mac: '80:AF:CA:12:6D:04', model: 'Роутер Basic', online: false, activated: true }
      ],
      full: {
        57: { id: 57, mac: 'A4:2B:B0:7C:19:E3', model: 'Роутер Pro', status: 'active', online: true, activated: true, clients: 9, uptime_sec: 961200, rx_bytes: 442381631488, tx_bytes: 40802189312, cpu_pct: 6, ram_pct: 41, polled_at: iso(now - 4 * 60000), until: iso(now + 27.6 * 86400000), active: true },
        31: { id: 31, mac: '80:AF:CA:12:6D:04', model: 'Роутер Basic', status: 'active', online: false, activated: true, clients: 3, uptime_sec: 86400, rx_bytes: 21474836480, tx_bytes: 2147483648, cpu_pct: 9, ram_pct: 52, polled_at: iso(now - 5.8 * 86400000), until: iso(now + 107 * 86400000), active: true }
      },
      nodes: {
        enabled: true,
        current: 'n2',
        nodes: [
          { id: 'auto', name: 'Авто', flag: '', auto: true },
          { id: 'n1', name: 'Нидерланды', flag: flag('NL'), auto: false },
          { id: 'n2', name: 'Германия', flag: flag('DE'), auto: false },
          { id: 'n3', name: 'Финляндия', flag: flag('FI'), auto: false }
        ]
      },
      wifi: [
        { id: 'default_radio0', ssid: 'Titan-2.4', band: '2,4 ГГц', password: 'Kv8#mT2q!pL', open: false },
        { id: 'default_radio1', ssid: 'Titan-5', band: '5 ГГц', password: 'Kv8#mT2q!pL', open: false },
        { id: 'guest', ssid: 'Titan-Guest', band: '2,4 ГГц', password: '', open: true }
      ],
      devices: [
        { mac: 'A4:83:E7:11:22:33', ip: '192.168.14.23', name: 'iPhone-Anna', active: true, wifi: true, kind: 'phone' },
        { mac: 'F0:B4:29:AA:BB:CC', ip: '192.168.14.40', name: 'Samsung-TV', active: true, wifi: true, kind: 'tv' },
        { mac: '3C:22:FB:44:55:66', ip: '192.168.14.31', name: 'MacBook-Pro', active: true, wifi: false, kind: 'computer' },
        { mac: 'B8:27:EB:01:02:03', ip: '192.168.14.57', name: '', active: true, wifi: true, kind: 'other' },
        { mac: 'D4:6E:0E:9A:8B:7C', ip: '192.168.14.64', name: 'redmi-note-12', active: false, wifi: false, kind: 'phone' }
      ]
    };
    D.renew = {
      has_client: true,
      subscription: { status: 'active', until: D.full[57].until, since: iso(now - 64 * 86400000), left: 27 },
      plans: [
        { id: 3, title: '1 месяц', months: 1, extra_days: 0, price: '399.00', old_price: '', price_per_month: '399.00', is_default: false, description: '' },
        { id: 4, title: '3 месяца', months: 3, extra_days: 0, price: '1090.00', old_price: '1197.00', price_per_month: '363.33', is_default: false, description: '' },
        { id: 5, title: '12 месяцев', months: 12, extra_days: 30, price: '3490.00', old_price: '4788.00', price_per_month: '290.83', is_default: true, description: '' }
      ]
    };
    return D;
  }

  // Ответы примера собираются здесь же: ни один запрос никуда не уходит
  function demoBackend(method, path, body) {
    const D = R.demoData;
    const q = /device_id=(\d+)/.exec(path);
    const devId = Number(q ? q[1] : (body && body.device_id)) || 57;
    const p = path.split('?')[0];
    const full = D.full[devId] || D.full[57];
    const nodesState = () => ({ ok: true, error: '', enabled: D.nodes.enabled, current: D.nodes.current, nodes: D.nodes.nodes });
    if (p === '/router') {
      return { body: { has_client: true, instruction_url: 'http://192.168.14.1/instruction', routers: D.routers, router: full, order: null, support: '', support_url: '', panel_url: 'http://192.168.14.1/' }, __delay: 600 };
    }
    if (!full.online && p !== '/renew' && p !== '/router/site-check' && p !== '/router/site-request') return { ok: false, error: 'offline' };
    switch (p) {
      case '/router/nodes': return { body: nodesState(), __delay: 1300 };
      case '/router/node': D.nodes.current = String(body.node_id); return { body: nodesState(), __delay: 1600 };
      case '/router/service': D.nodes.enabled = body.enabled === true; return { body: nodesState(), __delay: 1400 };
      case '/router/wifi':
        if (method === 'GET') return { body: { ok: true, error: '', networks: D.wifi } };
        if (body.check_only) return { ok: true, error: '' };
        D.wifi.forEach((n) => { if (!n.open) n.password = String(body.password); });
        return { body: { ok: true, error: '', networks: D.wifi }, __delay: 1800 };
      case '/router/devices': return { body: { ok: true, error: '', devices: D.devices, active: D.devices.filter((x) => x.active).length }, __delay: 1100 };
      case '/router/reboot':
      case '/router/update': return { ok: true, error: '' };
      case '/router/site-check': {
        const raw = String(body.site || '').trim().toLowerCase().replace(/^[a-z]+:\/\//, '').replace(/^www\./, '').split(/[/?#:]/)[0];
        if (!raw || raw.indexOf('.') < 0) return { ok: false, error: 'bad_site', message: 'Не похоже на адрес сайта.' };
        const verdict = !full.online ? 'router_offline' : /\.(ru|su|рф)$/.test(raw) ? 'local' : D.nodes.enabled ? (raw.length % 2 ? 'covered' : 'direct') : 'service_off';
        return { body: { ok: true, kind: 'proxy_domain', value: raw, site: raw, requested: false, verdict, covered_by: verdict === 'covered' ? [raw] : undefined }, __delay: 1500 };
      }
      case '/router/site-request': return { ok: true, error: '', created: true, site: String(body.site || '') };
      case '/renew':
        if (method === 'GET') return { body: D.renew };
        return { ok: false, error: 'В примере оплата не открывается. Откройте приложение в Telegram, чтобы продлить подписку.' };
      default: return { __status: 404, body: { error: 'Not Found' } };
    }
  }

  function startDemo() {
    if (R.demo) return;
    loadSeq++; // ответ настоящего сервера, который ещё в пути, в пример не попадёт
    R.saved = { data: R.data, state: R.state === 'loading' ? 'idle' : R.state, err: R.err, want: R.want, nodes: R.nodes, renew: R.renew };
    R.demo = true;
    R.demoData = demoData();
    R.data = null; R.err = null; R.state = 'idle'; R.want = 0; R.nodes = {}; R.renew = null;
    API.useDemo(demoBackend);
  }

  function stopDemo() {
    if (!R.demo) return;
    loadSeq++; // и наоборот: данные примера не подменят настоящий роутер, а его номер — номер для команд
    API.useDemo(null);
    const s = R.saved || {};
    R.demo = false;
    R.data = s.data || null; R.state = s.state || 'idle'; R.err = s.err || null; R.want = s.want || 0;
    R.nodes = s.nodes || {}; R.renew = s.renew || null; R.saved = null;
    if (location.hash !== '#router') location.hash = '#router';
    else show('', false);
  }

  /* ───────────── События ───────────── */

  view.addEventListener('click', (e) => {
    const b = e.target.closest('[data-r]');
    if (!b) return;
    const a = b.dataset.r;
    // Блокировка могла уже истечь, пока экран не перерисовывался, — тогда нажатие работает как обычно
    const lock = b.dataset.off && cur() ? lockOf(cur(), a) : null;
    if (lock) {
      T.haptic('warning');
      T.toast(lock.toast, false);
      return;
    }
    T.haptic('impact');
    switch (a) {
      case 'refresh':
      case 'recheck':
      case 'retry':
        if (R.state === 'loading') return;
        // Экран не перерисовываем до ответа — показываем ожидание прямо на нажатой кнопке
        if (a === 'refresh') b.classList.add('is-spinning');
        else if (a === 'recheck') {
          b.disabled = true;
          b.innerHTML = btnBusy('Проверяем…');
          R.recheck = cur() ? heroMode(cur()) : '';
        }
        load(R.want, { silent: !!R.data });
        break;
      case 'pick': {
        const x = routers()[Number(b.dataset.i)];
        if (!x || !Number.isInteger(x.id) || x.id === R.want || R.switching) return;
        R.switching = x.id;
        render();
        load(x.id, { silent: true });
        break;
      }
      case 'service': {
        const n = R.nodes[did(cur())];
        if (!n || n.st !== 'ok' || n.busy) return;
        if (n.enabled) confirmServiceOff(); else setService(true);
        break;
      }
      case 'service-on': {
        // Включение — без лишних вопросов; состояние всё равно берём из ответа
        const n = R.nodes[did(cur())];
        if (n && n.st === 'ok' && !n.busy && !n.enabled) setService(true);
        break;
      }
      case 'more': {
        R.more = !R.more;
        const hero = b.closest('.rhero');
        if (hero) hero.classList.toggle('is-more', R.more);
        b.setAttribute('aria-expanded', String(R.more));
        break;
      }
      case 'nodes': openNodes(); break;
      case 'nodes-retry': loadNodes(did(cur())); break;
      case 'wifi': openWifi(); break;
      case 'devices': openDevices(); break;
      case 'site': openSite(); break;
      case 'reboot': openCommand('reboot'); break;
      case 'update': openCommand('update'); break;
      case 'panel': openPanel(); break;
      case 'guide': location.hash = '#setup'; break;
      case 'support': T.openExternal(support()); break;
      // Истёкшую подписку продлевают через поддержку: кнопка так и подписана — сразу туда, без листа-тупика
      case 'renew': if (viaSupport()) T.openExternal(support()); else openRenew(); break;
      case 'demo': location.hash = '#router-demo'; break;
      case 'demo-exit': stopDemo(); break;
      case 'close-app': try { T.tg.close(); } catch (ex) { /* старый клиент */ } break;
      default: break;
    }
  });

  /* ───────────── Связь с каркасом ───────────── */

  function show(sub, entering) {
    if (sub === 'demo') startDemo();
    const guide = sub === 'guide';
    const was = R.sub;
    if (guide && was !== 'guide') R.mainScroll = T.screen.scrollTop;
    R.sub = guide ? 'guide' : '';
    if ((T.S.auth || R.demo) && R.state === 'idle' && !guide) { load(R.want); return; }
    // Фоновая подгрузка для главной упала (скажем, 504 при запуске) — при входе на вкладку пробуем ещё
    // раз сами: запрос дешёвый, без роутера и лимитов, а экран ошибки за мимолётный сбой пугал бы
    if (entering && T.S.auth && !R.demo && R.state === 'error' && !R.data && !guide) { load(R.want); return; }
    if (entering && !R.demo && R.state === 'ok' && Date.now() - R.loadedAt > 60000 && !guide) {
      render();
      load(R.want, { silent: true, quiet: true });
      return;
    }
    render();
    if (was !== R.sub) T.screen.scrollTop = guide ? 0 : R.mainScroll;
    // Роутер уже подгружен для главной — блок «Доступ» спрашиваем теперь, когда экран открыт
    afterLoad();
  }

  function back(sub) {
    if (sub === 'guide') { location.hash = '#router'; return true; }
    // «Назад» из примера — к своему экрану роутера, а не на главную с так и не выключенным примером
    if (sub === 'demo' && R.demo) { stopDemo(); return true; }
    return false;
  }

  function init() {
    // /home приходит позже экрана роутера: из него ссылка на бота (оплата доставки в заказе)
    // и подсказка «продлить через поддержку», пока нет ответа /renew
    T.on('home', () => {
      if (T.current() !== 'router' || R.sub === 'guide' || R.demo || !R.data) return;
      const r = cur();
      if (!r && R.data.order) render();
      else if (r && !R.renew && !isGone(r) && r.activated && termOf(r).st === 'expired') {
        renderHero(true);
        const box = $('#r-subs', view);
        if (box) box.outerHTML = subsBlock(r);
      }
    });
    T.on('resume', () => {
      if (renewCtl && renewCtl.st.phase === 'waiting') { renewCtl.recheck(); return; }
      if (T.current() === 'router' && !R.demo && R.state === 'ok' && Date.now() - R.loadedAt > 60000) load(R.want, { silent: true, quiet: true });
    });
  }

  T.views.router = {
    init,
    show,
    back,
    summary,
    preload() { if (R.state === 'idle' && !R.demo) load(0, { silent: true, quiet: true }); },
    openRenew
  };
})();
