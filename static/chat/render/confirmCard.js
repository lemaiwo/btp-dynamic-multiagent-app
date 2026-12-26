// The confirmation card of a connector request (a mail, a meeting, a Teams
// message, a file upload, a run of an MCP tool) and the "Sign in" notice of a
// connector, in an answer. The card is TEXT ONLY: title, account, every field
// and the whole body exactly as the server stored what will be sent, never
// markdown and never HTML. Two buttons, both named by the action ("Send" /
// "Don't send", "Upload" / "Don't upload", ...); neither has the focus by
// default and neither is a default action (they are plain type="button"
// buttons outside any form). Both are disabled while a decision is on its way.
// The card updates from the decision's answer; a 409 shows the server's fixed
// text and the card is read again.

import * as api from '../api.js';
import {
  TEXTS, normalizeCard, cardOfPart, cardButtons, cardAccount, cardStatusText, shownStatus, bodyLabel, visibleValue,
  partText, partShowsNotice, typeLabel,
} from '../connectors.js';
import { startSignIn } from '../connectorSignin.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}
let seq = 0;
const MAX_TIMER = 2 ** 31 - 1;

/**
 * createConfirmCard(card, {conversationId, decide, reread, now}) -> {el, update(card), card()}
 * `card` is a normalized Card (connectors.normalizeCard).
 */
export function createConfirmCard(initial, {
  conversationId, decide = api.decideConfirmation, reread = api.getConfirmation, now = () => Date.now(),
} = {}) {
  let card = initial;
  let busy = false;
  let timer = null;
  const id = `cc-${++seq}`;
  const root = el('section', 'confirm-card');
  root.setAttribute('aria-labelledby', `${id}-title`);
  root.setAttribute('aria-describedby', `${id}-status`);
  const head = el('header', 'cc-head');
  const title = el('h4', 'cc-title');
  title.id = `${id}-title`;
  const source = el('span', 'cc-source');
  head.append(title, source);
  const fields = el('dl', 'cc-fields');
  const bodyWrap = el('div', 'cc-body-wrap');
  const bodyLab = el('p', 'cc-body-label');
  bodyLab.id = `${id}-body`;
  const body = el('div', 'cc-body');
  body.tabIndex = 0; // a long body scrolls with the keyboard too
  body.setAttribute('role', 'region');
  body.setAttribute('aria-labelledby', bodyLab.id);
  body.dir = 'auto';
  bodyWrap.append(bodyLab, body);
  const status = el('p', 'cc-status');
  status.id = `${id}-status`;
  status.setAttribute('role', 'status');
  const error = el('p', 'cc-error');
  error.setAttribute('role', 'alert');
  error.hidden = true;
  const actions = el('div', 'cc-actions');
  const decline = el('button', 'btn cc-decline');
  decline.type = 'button';
  const go = el('button', 'btn cc-confirm');
  go.type = 'button';
  actions.append(decline, go);
  root.append(head, fields, bodyWrap, status, error, actions);

  function render() {
    const shown = shownStatus(card, now());
    root.className = `confirm-card status-${shown}`;
    root.dataset.id = card.id;
    title.textContent = visibleValue(card.title);
    source.textContent = card.connector.name ? `${card.connector.name} \u00b7 ${typeLabel(card.connector.type)}` : '';
    source.hidden = !card.connector.name;
    fields.replaceChildren();
    const account = cardAccount(card);
    const rows = account === null ? card.fields : [{ label: TEXTS.card_account, value: account }, ...card.fields];
    for (const f of rows) {
      const row = el('div', 'cc-field');
      const dd = el('dd', null, visibleValue(f.value));
      dd.dir = 'auto';
      row.append(el('dt', null, f.label), dd);
      fields.appendChild(row);
    }
    fields.hidden = !rows.length;
    bodyWrap.hidden = !card.body;
    bodyLab.textContent = bodyLabel(card.body);
    if (body.textContent !== card.body) body.textContent = card.body;
    const st = cardStatusText(card, now());
    status.textContent = st.text;
    status.className = `cc-status tone-${st.tone}`;
    const b = cardButtons(card);
    go.textContent = b.confirm || '';
    go.hidden = !b.confirm; // an action outside the closed list: the server would refuse it
    decline.textContent = b.decline;
    const pending = shown === 'pending';
    actions.hidden = !pending;
    go.disabled = busy || !pending || !b.confirm;
    decline.disabled = busy || !pending;
    root.setAttribute('aria-busy', String(busy));
    armExpiry();
  }

  // a pending card turns into "expired" at its expires_at without a reload
  function armExpiry() {
    if (timer != null) { clearTimeout(timer); timer = null; }
    if (card.status !== 'pending' || !card.expires_at) return;
    const at = Date.parse(card.expires_at);
    if (!Number.isFinite(at)) return;
    const wait = at - now();
    if (wait > 0 && wait < MAX_TIMER) timer = setTimeout(() => { timer = null; render(); }, wait + 50);
  }

  function showError(text) {
    error.textContent = text || '';
    error.hidden = !text;
  }

  async function act(decision) {
    if (busy || shownStatus(card, now()) !== 'pending') return;
    busy = true;
    showError('');
    if (decision === 'confirm') { status.textContent = TEXTS.card_sending; status.className = 'cc-status tone-wait'; }
    go.disabled = true;
    decline.disabled = true;
    root.setAttribute('aria-busy', 'true');
    let reload = false;
    try {
      const next = normalizeCard(await decide(conversationId, card.id, decision, card.digest));
      if (next && next.id === card.id) card = next;
    } catch (e) {
      if (e?.status === 409) { showError(e.detail || TEXTS.card_decide_failed); reload = true; }
      else if (e?.status === 404) showError(e.detail || TEXTS.card_unreadable);
      // 403 / 413 / 422: the server's fixed text; anything else the local one
      else if (e?.status !== 401) showError([403, 413, 422].includes(e?.status) && typeof e?.detail === 'string' && e.detail ? e.detail : TEXTS.card_decide_failed);
    } finally {
      busy = false;
    }
    if (reload) {
      try {
        const fresh = normalizeCard(await reread(conversationId, card.id));
        if (fresh && fresh.id === card.id) card = fresh;
      } catch { /* the card keeps what it has */ }
    }
    const hadFocus = root.contains(document.activeElement) || document.activeElement === document.body;
    render();
    // the buttons are gone once decided: the focus goes to what the card says now, not to the page
    if (actions.hidden && hadFocus) { status.tabIndex = -1; status.focus(); }
  }
  go.addEventListener('click', () => act('confirm'));
  decline.addEventListener('click', () => act('decline'));

  render();
  return {
    el: root,
    update(next) { if (next && next.id === card.id && !busy) { card = next; render(); } },
    card: () => card,
  };
}

/** The "Sign in" notice of a connector part: text, the notice of a first sign-in, the button and its status. */
export function createConnectorPart(part, { begin = startSignIn } = {}) {
  let current = part;
  const root = el('div', 'connector-part');
  root.setAttribute('role', 'group');
  const text = el('p', 'cp-text');
  const notice = el('p', 'cp-notice', TEXTS.notice);
  const row = el('div', 'cp-actions');
  const btn = el('button', 'btn small cp-signin', TEXTS.sign_in);
  btn.type = 'button';
  const status = el('span', 'cp-status');
  status.setAttribute('role', 'status');
  row.append(btn, status);
  root.append(text, notice, row);
  let connected = false;
  function render() {
    text.textContent = partText(current);
    root.setAttribute('aria-label', `${current.name}: sign-in`);
    notice.hidden = connected || !partShowsNotice(current);
    btn.textContent = current.status === 'needs_sign_in' ? TEXTS.sign_in : TEXTS.sign_in_again;
    btn.setAttribute('aria-label', `${btn.textContent}: ${current.name}`);
    btn.hidden = connected;
  }
  btn.addEventListener('click', () => {
    const h = begin(current.connector_id, {
      onEnd: (reason) => {
        btn.disabled = false;
        if (reason === 'connected') { connected = true; status.textContent = TEXTS.part_connected; root.classList.add('done'); render(); }
        else if (reason === 'timeout') status.textContent = TEXTS.signin_timeout;
        else status.textContent = '';
      },
    });
    if (!h) { status.textContent = TEXTS.popup_blocked; return; }
    btn.disabled = true;
    status.textContent = TEXTS.waiting;
  });
  render();
  return { el: root, update(next) { if (!connected && next.status !== current.status) { current = next; render(); } } };
}

/**
 * Fill an answer's `.connect-slot` from its `connector` and `confirm` parts;
 * components are kept per id so a decision in flight and a sign-in window
 * survive the re-renders of a streaming turn.
 */
export function updateConnectSlot(slot, message, { conversationId = null } = {}) {
  const parts = message.parts || [];
  const conn = parts.filter((p) => p.type === 'connector');
  const cards = parts.filter((p) => p.type === 'confirm');
  if (!slot._items) slot._items = new Map();
  const keep = new Set();
  const order = [];
  for (const p of conn) {
    const key = `conn:${p.connector_id}`;
    keep.add(key);
    let c = slot._items.get(key);
    if (!c) { c = createConnectorPart(p); slot._items.set(key, c); } else c.update(p);
    order.push(c.el);
  }
  for (const p of cards) {
    const card = p.card ? normalizeCard(p.card) : cardOfPart(p);
    if (!card) continue;
    const key = `card:${card.id}`;
    keep.add(key);
    let c = slot._items.get(key);
    const sig = JSON.stringify(card);
    if (!c) { c = createConfirmCard(card, { conversationId }); c.sig = sig; slot._items.set(key, c); }
    else if (c.sig !== sig) { c.sig = sig; c.update(card); }
    order.push(c.el);
  }
  for (const k of [...slot._items.keys()]) if (!keep.has(k)) slot._items.delete(k);
  const same = order.length === slot.children.length && order.every((n, i) => slot.children[i] === n);
  if (!same) slot.replaceChildren(...order);
  slot.hidden = !order.length;
}
