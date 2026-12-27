// The Connectors page (#/connectors): the connectors the admin offers to this
// user (GET /my/connectors), each with a switch "Use in my conversations"
// (PUT .../{id}), its status ("Connected as ...", "Sign-in expired", "Shared
// access, not your own account"), a Sign in button that opens the sign-in
// window inside the click and re-reads the list every 2 s while it is open
// (connectorSignin.js), the fixed notice before the first sign-in of a
// connector that reads the user's content (mail, calendar, Teams,
// SharePoint), and Disconnect (asked first; it names every connector of the
// same sign-in). Everything of the server is inserted as text.

import * as api from '../api.js';
import {
  TEXTS, SIGN_IN_STATUSES, normalizeConnectors, normalizeItem, enabledCount, statusText, needsSignIn, signInLabel, canDisconnect, isUnavailable,
  showsNotice, sharedNames, sharesText, disconnectText, typeLabel,
} from '../connectors.js';
import { startSignIn, signingIn } from '../connectorSignin.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}
function button(label, className, onClick) {
  const b = el('button', className, label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}
let rowSeq = 0;

/** createConnectorsPage(root, {notify, begin}) -> {load, show, hide, data} */
export function createConnectorsPage(root, { notify, begin = startSignIn }) {
  const data = { limit: 10, items: [], loaded: false, error: null };
  const busy = new Set();       // ids with a PUT or DELETE in flight
  const messages = new Map();   // id -> a status line of the row (waiting, blocked, timeout)
  let shown = false;
  let loadSeq = 0;

  const page = el('div', 'agents-page connectors-page');
  page.hidden = true;
  const head = el('div', 'page-head');
  const back = el('a', 'back-link', '\u2190 Back to chat');
  back.href = '#/';
  head.append(back, el('h2', 'page-title', TEXTS.title), el('p', 'page-intro', TEXTS.intro));
  const count = el('p', 'connectors-count');
  count.setAttribute('aria-live', 'polite');
  const panel = el('div', 'connectors-list');
  page.append(head, count, panel);
  root.appendChild(page);

  // ---- the question before a disconnect (Cancel has the focus) ----
  const dlg = document.createElement('dialog');
  dlg.className = 'confirm connectors-confirm';
  dlg.setAttribute('aria-labelledby', 'connectors-confirm-title');
  const dTitle = el('h3');
  dTitle.id = 'connectors-confirm-title';
  const dText = el('p');
  const dRow = el('div', 'confirm-actions');
  let pending = null;
  const dCancel = button('Cancel', 'btn', () => { pending = null; dlg.close(); });
  const dOk = button(TEXTS.disconnect, 'btn danger', () => { const fn = pending; pending = null; dlg.close(); if (fn) fn(); });
  dRow.append(dCancel, dOk);
  dlg.append(dTitle, dText, dRow);
  document.body.appendChild(dlg);

  function apply(list) {
    data.limit = list.limit;
    data.items = list.items;
    // a sign-in finished elsewhere: a stale waiting/timeout line must not outlive the status that needed it
    for (const i of list.items) if (!SIGN_IN_STATUSES.has(i.status)) messages.delete(i.id);
    data.loaded = true;
    data.error = null;
  }

  async function load() {
    const mine = ++loadSeq;
    try {
      const answer = normalizeConnectors(await api.listConnectors());
      if (mine !== loadSeq) return;
      apply(answer);
    } catch (e) {
      if (mine !== loadSeq) return;
      if (e?.status !== 401) data.error = TEXTS.load_failed;
    }
    render();
  }

  function render() {
    panel.replaceChildren();
    if (data.error) {
      const p = el('p', 'page-error', data.error);
      p.setAttribute('role', 'alert');
      panel.append(p, button('Try again', 'btn', () => load()));
      count.textContent = '';
      return;
    }
    if (!data.loaded) { panel.appendChild(el('p', 'page-loading', 'Loading\u2026')); count.textContent = ''; return; }
    const n = enabledCount(data.items);
    count.textContent = data.items.length ? `${n} of ${data.limit} enabled` : '';
    if (!data.items.length) { panel.appendChild(el('p', 'empty-sub connectors-empty', TEXTS.empty)); return; }
    const ul = el('ul', 'rows connectors-rows');
    for (const it of data.items) ul.appendChild(row(it, n >= data.limit));
    panel.appendChild(ul);
  }

  function row(it, full) {
    const li = el('li', `row connector-row status-${it.status}${it.enabled ? '' : ' off'}`);
    li.dataset.id = it.id;
    const hid = `connector-${++rowSeq}`;
    const main = el('div', 'row-main');
    const name = el('span', 'row-name connector-name', it.name);
    name.id = hid;
    const tag = el('span', 'connector-type', typeLabel(it.type));
    name.append(document.createTextNode(' '), tag);
    if (it.audience === 'advanced') name.appendChild(el('span', 'badge dev', TEXTS.advanced));
    main.appendChild(name);
    if (it.description) main.appendChild(el('span', 'row-desc', it.description));
    if (it.enabled) {
      const st = statusText(it);
      const line = el('span', `connector-status tone-${st.tone}`, st.text);
      main.appendChild(line);
    }
    const shares = sharesText(sharedNames(it, data.items));
    if (shares) main.appendChild(el('span', 'row-meta connector-shares', shares));
    if (it.enabled && showsNotice(it)) {
      const n = el('p', 'connector-notice', TEXTS.notice);
      n.id = `${hid}-notice`;
      main.appendChild(n);
    }
    const msg = messages.get(it.id);
    if (msg) {
      const m = el('p', 'connector-message', msg);
      m.setAttribute('role', 'status');
      main.appendChild(m);
    }
    li.appendChild(main);

    const act = el('div', 'row-actions connector-actions');
    if (isUnavailable(it)) {
      const h = el('p', 'connector-unavailable', TEXTS.unavailable_hint);
      h.id = `${hid}-gone`;
      main.appendChild(h);
      const b = button(TEXTS.remove, 'btn small ghost danger-text connector-remove', () => remove(it));
      b.setAttribute('aria-label', `${TEXTS.remove}: ${it.name}`);
      b.setAttribute('aria-describedby', h.id);
      b.disabled = busy.has(it.id);
      act.appendChild(b);
      li.appendChild(act);
      return li;
    }
    const sw = el('label', 'connector-switch');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.className = 'switch connector-toggle';
    box.setAttribute('role', 'switch');
    box.checked = it.enabled;
    box.setAttribute('aria-label', `${TEXTS.use}: ${it.name}`);
    box.disabled = busy.has(it.id) || (!it.enabled && full);
    if (!it.enabled && full) {
      const hint = el('span', 'connector-limit', TEXTS.limit_hint);
      hint.id = `${hid}-limit`;
      box.setAttribute('aria-describedby', hint.id);
      main.appendChild(hint);
    }
    box.addEventListener('change', () => toggle(it, box.checked));
    sw.append(box, el('span', null, TEXTS.use));
    act.appendChild(sw);
    if (needsSignIn(it)) {
      const label = signInLabel(it);
      const b = button(label, 'btn small primary connector-signin', () => signIn(it));
      b.setAttribute('aria-label', `${label}: ${it.name}`);
      if (showsNotice(it)) b.setAttribute('aria-describedby', `${hid}-notice`);
      b.disabled = busy.has(it.id) || signingIn(it.id);
      act.appendChild(b);
    }
    if (canDisconnect(it)) {
      const b = button(TEXTS.disconnect, 'btn small ghost danger-text connector-disconnect', () => askDisconnect(it));
      b.setAttribute('aria-label', `${TEXTS.disconnect}: ${it.name}`);
      b.disabled = busy.has(it.id);
      act.appendChild(b);
    }
    li.appendChild(act);
    return li;
  }

  function replaceItem(raw) {
    const item = normalizeItem(raw);
    if (!item) return false;
    data.items = data.items.map((i) => (i.id === item.id ? item : i));
    return true;
  }

  async function toggle(it, on) {
    busy.add(it.id);
    messages.delete(it.id);
    render();
    try {
      const answer = await api.setConnectorEnabled(it.id, on);
      if (!replaceItem(answer)) await load();
    } catch (e) {
      if (e?.status === 409) notify(e.detail || TEXTS.limit, 'error');
      else if (e?.status === 404) { notify(e.detail || TEXTS.enable_failed, 'error'); busy.delete(it.id); await load(); return; }
      else if (e?.status !== 401) notify(e?.detail || TEXTS.enable_failed, 'error');
    } finally {
      busy.delete(it.id);
    }
    render(); // a refused change shows the stored state again
  }

  // an entry no longer offered: switching it off removes it from the list and frees its place
  async function remove(it) {
    busy.add(it.id);
    render();
    try {
      await api.setConnectorEnabled(it.id, false);
      data.items = data.items.filter((i) => i.id !== it.id);
      messages.delete(it.id);
      notify(TEXTS.removed);
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || TEXTS.remove_failed, 'error');
    } finally {
      busy.delete(it.id);
    }
    render();
  }

  // must run inside the click: the browser blocks a window opened later
  function signIn(it) {
    const h = begin(it.id, {
      onUpdate: (list) => { if (shown) { apply(list); render(); } },
      onEnd: (reason, item) => {
        if (reason === 'connected') { messages.delete(it.id); notify(TEXTS.signed_in); }
        else if (reason === 'timeout') messages.set(it.id, TEXTS.signin_timeout);
        else messages.delete(it.id);
        if (item && reason !== 'stopped') replaceItem(item);
        if (shown) render();
      },
    });
    if (!h) messages.set(it.id, TEXTS.popup_blocked);
    else messages.set(it.id, TEXTS.waiting);
    render();
  }

  function askDisconnect(it) {
    const q = disconnectText(it, data.items);
    dTitle.textContent = q.title;
    dText.textContent = q.text;
    pending = async () => {
      busy.add(it.id);
      render();
      try {
        await api.disconnectConnector(it.id);
        notify(TEXTS.disconnected);
      } catch (e) {
        if (e?.status !== 401) notify(e?.detail || TEXTS.disconnect_failed, 'error');
      } finally {
        busy.delete(it.id);
      }
      await load();
    };
    dlg.showModal();
    dCancel.focus();
  }

  // coming back to the tab or window re-reads the list (a sign-in may have finished in another tab)
  const refresh = () => { if (shown && document.visibilityState !== 'hidden') load(); };
  let listening = false;
  function listen(on) {
    if (on === listening) return;
    listening = on;
    const f = on ? 'addEventListener' : 'removeEventListener';
    document[f]('visibilitychange', refresh);
    window[f]('focus', refresh);
  }

  return {
    load,
    async show() { shown = true; listen(true); page.hidden = false; render(); await load(); },
    hide() {
      shown = false;
      listen(false);
      page.hidden = true;
      if (dlg.open) { pending = null; dlg.close(); }
    },
    data: () => data,
  };
}
