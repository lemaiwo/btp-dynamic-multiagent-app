// The inbox page: two tabs (Waiting, Decided), the list, and the detail of the
// selected item, where a person approves or rejects an approval, or answers or
// declines an input. Every server value reaches the DOM as text (textContent /
// .value): the text to decide on is model and SAP output.
//
// Polling: GET /items (and /count) every `pollMs` while the page is visible,
// stopped for good after a 401 or 403. A refresh re-renders the LIST only, so
// a note or an answer being typed in the detail survives it.

import * as api from './api.js';
import {
  TEXTS, kindLabel, placeOf, waitingText, expiresText, decidedText, doneText,
  checkNote, checkAnswer, decisionBody, contextOf,
} from './inbox.js';

const TABS = [
  { id: 'waiting', label: 'Waiting' },
  { id: 'decided', label: 'Decided' },
];

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

const narrow = () => typeof matchMedia === 'function' && matchMedia('(max-width: 760px)').matches;

export function createInboxPage(root, {
  notify = () => {}, now = () => new Date(), offset, pollMs = 15000, doc = document, onUnauthorized = null,
} = {}) {
  const when = () => ({ now: now(), offset });
  let tab = 'waiting';
  let list = [];
  let loaded = false;
  let selectedId = null;
  let current = null; // the item shown in the detail
  let stopped = false;
  let started = false;
  let timer = null;
  let listSeq = 0;
  let detailSeq = 0;
  let sending = false;

  // ---- static frame ----
  root.classList.add('inbox-page');
  const bar = el('div', 'inbox-bar');
  const tabsEl = el('div', 'tabs');
  tabsEl.setAttribute('role', 'tablist');
  tabsEl.setAttribute('aria-label', 'Inbox');
  const tabBtns = TABS.map((t) => {
    const b = el('button', 'tab');
    b.type = 'button';
    b.dataset.tab = t.id;
    b.id = `inbox-tab-${t.id}`;
    b.setAttribute('role', 'tab');
    b.setAttribute('aria-controls', 'inbox-list');
    b.append(document.createTextNode(t.label));
    if (t.id === 'waiting') b.appendChild(el('span', 'tab-count', ''));
    b.addEventListener('click', () => showTab(t.id));
    b.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const next = tabBtns[(tabBtns.indexOf(b) + 1) % tabBtns.length];
      next.focus();
      showTab(next.dataset.tab);
    });
    return b;
  });
  tabsEl.append(...tabBtns);
  bar.appendChild(tabsEl);

  const message = el('p', 'inbox-message');
  message.setAttribute('role', 'status');
  message.hidden = true;

  const panes = el('div', 'inbox-panes');
  const listPane = el('section', 'inbox-list-pane');
  listPane.setAttribute('aria-label', 'Items');
  const ul = el('ul', 'inbox-list');
  ul.id = 'inbox-list';
  ul.setAttribute('role', 'tabpanel');
  const empty = el('p', 'inbox-empty');
  empty.hidden = true;
  listPane.append(ul, empty);
  const detail = el('section', 'inbox-detail');
  detail.setAttribute('aria-label', 'Selected item');
  panes.append(listPane, detail);
  root.replaceChildren(bar, message, panes);

  // ---- rendering ----
  function renderTabs(count) {
    for (const b of tabBtns) {
      const on = b.dataset.tab === tab;
      b.classList.toggle('on', on);
      b.setAttribute('aria-selected', String(on));
      b.tabIndex = on ? 0 : -1;
    }
    if (count !== undefined) {
      const c = tabBtns[0].querySelector('.tab-count');
      c.textContent = Number.isInteger(count) && count >= 0 ? String(count) : '';
    }
    ul.setAttribute('aria-labelledby', `inbox-tab-${tab}`);
  }

  function kindTag(kind) {
    const t = el('span', 'kind-tag', kindLabel(kind));
    t.dataset.kind = kind === 'input' ? 'input' : 'approval';
    return t;
  }

  function renderList() {
    ul.replaceChildren();
    for (const item of list) {
      const li = el('li', 'inbox-row');
      const active = item.id === selectedId;
      li.classList.toggle('active', active);
      const b = el('button', 'inbox-row-btn');
      b.type = 'button';
      if (active) b.setAttribute('aria-current', 'true');
      const head = el('span', 'inbox-row-head');
      head.append(kindTag(item.kind), el('span', 'inbox-title', item.title || ''));
      b.append(head, el('span', 'inbox-where', `${item.workflow_name || ''} · ${placeOf(item)}`));
      if (tab === 'waiting') {
        b.append(el('span', 'inbox-when', waitingText(item, when())), el('span', 'inbox-expires', expiresText(item, when())));
      } else {
        b.append(el('span', 'inbox-when', decidedText(item, when())));
      }
      b.addEventListener('click', () => select(item.id));
      li.appendChild(b);
      ul.appendChild(li);
    }
    empty.hidden = !loaded || list.length > 0;
    empty.textContent = tab === 'waiting' ? TEXTS.empty_waiting : TEXTS.empty_decided;
  }

  function renderDetailEmpty() {
    detail.replaceChildren(el('p', 'detail-empty', TEXTS.pick));
  }

  function backButton() {
    const b = el('button', 'btn ghost small inbox-back', 'Back to the list');
    b.type = 'button';
    b.addEventListener('click', () => {
      root.classList.remove('showing-detail');
      const row = ul.querySelector('li.active button');
      if (row) row.focus();
    });
    return b;
  }

  function block(label, node) {
    const d = el('div', 'detail-block');
    d.append(el('h3', 'detail-label', label), node);
    return d;
  }

  function field(label, className, errorClass, id) {
    const f = el('div', 'field');
    const l = el('label', 'field-label', label);
    l.htmlFor = id;
    const ta = el('textarea', className);
    ta.id = id;
    ta.rows = className === 'detail-answer' ? 5 : 3;
    const err = el('p', `field-error ${errorClass}`);
    err.hidden = true;
    err.id = `${id}-error`;
    ta.setAttribute('aria-describedby', err.id);
    f.append(l, ta, err);
    return { f, ta, err };
  }

  function renderDetail(item, { message: msg = '' } = {}) {
    const nodes = [backButton()];
    const head = el('div', 'detail-head');
    const title = el('h2', 'detail-title', item.title || '');
    title.tabIndex = -1;
    head.append(kindTag(item.kind), title);
    nodes.push(head, el('p', 'detail-where', `${item.workflow_name || ''} · ${placeOf(item)}`));
    const waiting = item.status === 'waiting';
    if (waiting) {
      nodes.push(el('p', 'detail-when', `${waitingText(item, when())} · ${expiresText(item, when())}`));
    } else {
      const st = el('p', 'detail-status', decidedText(item, when()));
      st.dataset.status = String(item.status || '');
      nodes.push(st);
    }
    if (item.kind === 'input' && typeof item.question === 'string' && item.question) {
      nodes.push(block('Question', el('p', 'detail-question', item.question)));
    }
    const context = contextOf(item);
    if (context || item.kind !== 'input') {
      nodes.push(block(item.kind === 'input' ? 'What the workflow sent' : 'To approve', el('pre', 'detail-text', context)));
    }
    if (!waiting) {
      if (typeof item.answer === 'string' && item.answer) nodes.push(block('Answer', el('p', 'detail-answer-view', item.answer)));
      if (typeof item.note === 'string' && item.note) nodes.push(block('Note', el('p', 'detail-note-view', item.note)));
    }
    const error = el('p', 'form-error detail-error');
    error.setAttribute('role', 'alert');
    error.textContent = msg;
    error.hidden = !msg;

    if (!waiting) {
      nodes.push(error);
      detail.replaceChildren(...nodes);
      return;
    }
    const form = el('div', 'detail-decide');
    let answer = null;
    if (item.kind === 'input') {
      answer = field('Your answer', 'detail-answer', 'answer-error', 'inbox-answer');
      form.appendChild(answer.f);
    }
    const note = field('Note (optional)', 'detail-note', 'note-error', 'inbox-note');
    form.appendChild(note.f);
    const actions = el('div', 'detail-actions');
    const choices = item.kind === 'input'
      ? [['answer', 'Send answer'], ['reject', 'Decline']]
      : [['approve', 'Approve'], ['reject', 'Reject']];
    const btns = choices.map(([decision, label]) => {
      const b = el('button', `btn decide${decision === 'reject' ? ' decide-reject' : ''}`, label);
      b.type = 'button';
      b.dataset.decision = decision;
      b.addEventListener('click', () => send(item, decision, { note, answer, btns, error }));
      return b;
    });
    actions.append(...btns);
    form.append(error, actions);
    nodes.push(form);
    detail.replaceChildren(...nodes);
  }

  function showFieldError(f, text) {
    if (!f) return;
    f.err.textContent = text;
    f.err.hidden = !text;
    f.f.classList.toggle('invalid', !!text);
    if (text) f.ta.setAttribute('aria-invalid', 'true'); else f.ta.removeAttribute('aria-invalid');
  }

  // ---- loading ----
  function failedForGood(e) {
    if (e?.status === 401) {
      stop();
      if (typeof onUnauthorized === 'function') onUnauthorized();
      return true;
    }
    if (e?.status === 403) {
      stop();
      message.textContent = TEXTS.forbidden;
      message.hidden = false;
      message.classList.add('error');
      bar.hidden = true;
      panes.hidden = true;
      return true;
    }
    return false;
  }

  async function load() {
    if (stopped && started) return;
    const seq = ++listSeq;
    const forTab = tab;
    try {
      const [items, count] = await Promise.all([api.listItems(forTab), api.getCount()]);
      if (seq !== listSeq || forTab !== tab) return;
      list = Array.isArray(items) ? items.filter((x) => x && typeof x === 'object') : [];
      loaded = true;
      message.hidden = true;
      renderTabs(Number(count?.waiting));
      renderList();
    } catch (e) {
      if (seq !== listSeq) return;
      if (failedForGood(e)) return;
      message.textContent = TEXTS.load_failed;
      message.classList.add('error');
      message.hidden = false;
    }
  }

  async function select(id) {
    selectedId = id;
    current = null;
    root.classList.add('showing-detail');
    renderList();
    const seq = ++detailSeq;
    detail.replaceChildren(backButton(), el('p', 'detail-empty', 'Loading…'));
    try {
      const item = await api.getItem(id);
      if (seq !== detailSeq) return;
      current = item;
      renderDetail(item);
      if (narrow()) detail.querySelector('.detail-title')?.focus();
    } catch (e) {
      if (seq !== detailSeq) return;
      if (failedForGood(e)) return;
      const err = el('p', 'form-error detail-error', e?.status === 404 && e.detail ? e.detail : TEXTS.item_failed);
      err.setAttribute('role', 'alert');
      detail.replaceChildren(backButton(), err);
    }
  }

  async function send(item, decision, { note, answer, btns, error }) {
    if (sending) return;
    error.hidden = true;
    error.textContent = '';
    const noteErr = checkNote(note.ta.value);
    const answerErr = decision === 'answer' ? checkAnswer(answer?.ta.value) : '';
    showFieldError(note, noteErr);
    showFieldError(answer, answerErr);
    if (noteErr || answerErr) {
      (answerErr ? answer.ta : note.ta).focus();
      return;
    }
    sending = true;
    for (const b of btns) b.disabled = true;
    const seq = ++detailSeq;
    try {
      const res = await api.decide(item.id, decisionBody(decision, { note: note.ta.value, answer: answer?.ta.value }));
      notify(doneText(decision, item.kind));
      if (seq === detailSeq && res && typeof res === 'object') { current = res; renderDetail(res); }
      load();
    } catch (e) {
      if (failedForGood(e)) return;
      if (e?.status === 409 || e?.status === 404) {
        // decided elsewhere, expired or gone: say so, then show the item as it is now
        const text = e.detail || TEXTS.send_failed;
        load();
        try {
          const fresh = await api.getItem(item.id);
          if (seq !== detailSeq) return;
          current = fresh;
          renderDetail(fresh, { message: text });
        } catch {
          if (seq !== detailSeq) return;
          const err = el('p', 'form-error detail-error', text);
          err.setAttribute('role', 'alert');
          detail.replaceChildren(backButton(), err);
        }
        return;
      }
      error.textContent = e?.status === 422 && e.detail ? e.detail : TEXTS.send_failed;
      error.hidden = false;
      for (const b of btns) b.disabled = false;
    } finally {
      sending = false;
    }
  }

  function showTab(id) {
    if (id === tab || !TABS.some((t) => t.id === id)) return;
    tab = id;
    selectedId = null;
    current = null;
    list = [];
    loaded = false;
    root.classList.remove('showing-detail');
    renderTabs();
    renderList();
    renderDetailEmpty();
    load();
  }

  // ---- polling ----
  function schedule() {
    clearTimeout(timer);
    timer = null;
    if (stopped || doc.visibilityState === 'hidden') return;
    timer = setTimeout(async () => {
      timer = null;
      await load();
      schedule();
    }, pollMs);
  }
  function onVisibility() {
    if (stopped) return;
    if (doc.visibilityState === 'hidden') { clearTimeout(timer); timer = null; return; }
    clearTimeout(timer);
    timer = null;
    load().then(schedule);
  }

  function start() {
    if (started) return;
    started = true;
    doc.addEventListener('visibilitychange', onVisibility);
    load().then(schedule);
  }
  function stop() {
    stopped = true;
    clearTimeout(timer);
    timer = null;
    doc.removeEventListener('visibilitychange', onVisibility);
  }

  renderTabs();
  renderList();
  renderDetailEmpty();
  return { start, stop, load, select, showTab, current: () => current };
}
