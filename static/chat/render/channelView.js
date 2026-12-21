// The channel view (#/ch/<id>): the fixed visibility notice, the queue strip
// ("Running: @x · Waiting: @y"), the thread (people and agents, each with an
// author label and a person / agent marker; an agent's answer is rendered
// like a chat answer with its tool activity), the confirmation card for the
// person who mentioned an agent that reads SAP as them, and the composer with
// the @mention autocomplete. Live through GET .../stream (reconnected with a
// catch-up read when it ends); read up to the newest message while shown.
// Everything of the server and the model is text, or goes through the
// DOMPurify markdown path of render/messages.js.

import * as api from '../api.js';
import {
  TEXTS, queueText, confirmText, awaitingFor, handOffText, mergeMessages, mergeMentions, lastPosition,
  mentionSegments, initials, timeOf, validateChannelName,
} from '../channels.js';
import { createComposer } from '../composer.js';
import { createMembersPanel } from './channelMembers.js';
import { updateAnswer } from './messages.js';
import { fileCards } from './files.js';
import { applyEvent, newAssistantMessage } from '../state.js';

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
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const TURN_EVENTS = new Set(['text', 'tool', 'agent', 'file', 'note', 'usage', 'done', 'error']);
const FINISHED = new Set(['done', 'failed', 'declined', 'skipped']);

/**
 * createChannelView(mount, {notify, getMe, getLimits, onChannel, onGone, onOpenFile, reconnectMs, readDelay})
 * -> {el, open(id), close(), join(token), currentId(), newChannel(), members}
 * `onChannel(detail | {id, unread})` keeps the sidebar and the title in step;
 * `onGone(id)` when the channel is gone for this user (left, deleted, 404).
 */
export function createChannelView(mount, {
  notify, getMe, getLimits = () => ({}), onChannel = null, onGone = null, onOpenFile = null,
  reconnectMs = [1000, 3000, 10000], readDelay = 600,
}) {
  // `watched`: the mentions this view saw open; only their outcomes go into the queue strip
  const st = { id: null, channel: null, messages: [], mentions: [], live: new Map(), seq: 0, lastRead: 0, watched: new Set() };
  let controller = null;
  let readTimer = null;
  let shown = false;
  let renderQueued = false;
  const busyConfirm = new Set();

  // ---- static frame ----
  const view = el('section', 'channel-view');
  view.hidden = true;
  view.setAttribute('aria-label', 'Channel');
  const top = el('div', 'ch-top');
  const topCol = el('div', 'column');
  const notice = el('p', 'ch-notice', TEXTS.notice);
  notice.setAttribute('role', 'note');
  const bar = el('div', 'ch-bar');
  const queue = el('div', 'ch-queue');
  queue.setAttribute('role', 'status');
  queue.setAttribute('aria-live', 'polite');
  queue.hidden = true;
  const membersBtn = button('Members', 'btn small ch-members-btn', () => { if (st.channel) members.open(st.channel); });
  membersBtn.setAttribute('aria-haspopup', 'dialog');
  bar.append(queue, membersBtn);
  topCol.append(notice, bar);
  top.appendChild(topCol);
  const log = el('section', 'log ch-log');
  log.setAttribute('role', 'log');
  log.setAttribute('aria-live', 'polite');
  log.setAttribute('aria-label', 'Channel messages');
  const list = el('div', 'column ch-messages');
  log.appendChild(list);
  const bottom = el('div', 'composer-wrap ch-composer-wrap');
  const bottomCol = el('div', 'column');
  const confirms = el('div', 'ch-confirms');
  const composerRoot = el('div', 'ch-composer');
  bottomCol.append(confirms, composerRoot);
  bottom.appendChild(bottomCol);
  view.append(top, log, bottom);
  mount.appendChild(view);

  const composer = createComposer(composerRoot, {
    getLimits,
    notify,
    dropZone: view,
    onSend: (text, files) => send(text, files),
    onStop: () => {},
    mentions: () => (Array.isArray(st.channel?.agents) ? st.channel.agents : []),
    placeholder: TEXTS.placeholder,
    hint: TEXTS.hint,
  });
  composerRoot.querySelector('textarea')?.setAttribute('aria-label', 'Message the channel');

  const members = createMembersPanel({
    notify,
    getMe,
    onChanged: (detail) => { st.channel = detail; reflectHeader(); onChannel?.(detail); },
    onGone: (id) => { onGone?.(id); },
  });

  const me = () => getMe?.()?.principal || '';
  const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden';

  // ---- the thread ----
  const nodes = new Map();
  let stick = true;
  log.addEventListener('scroll', () => { stick = log.scrollHeight - log.scrollTop - log.clientHeight < 96; });
  function scrollToBottom(force = false) { if (force || stick) log.scrollTop = log.scrollHeight; }

  function agentNames() { return (st.channel?.agents || []).map((a) => a?.name).filter(Boolean); }

  function head(name, kind, created) {
    const h = el('div', 'ch-head');
    const author = el('span', kind === 'agent' ? 'from ch-author' : 'ch-author', name);
    h.appendChild(author);
    const tag = el('span', `ch-kind ch-kind-${kind}`, kind === 'agent' ? 'Agent' : 'Person');
    h.appendChild(tag);
    const t = timeOf(created);
    if (t) {
      const time = el('time', 'ch-time', t);
      time.dateTime = String(created);
      time.title = new Date(String(created)).toLocaleString();
      h.appendChild(time);
    }
    return h;
  }

  function avatar(name, kind) {
    const a = el('span', `ch-avatar ch-avatar-${kind}`, kind === 'agent' ? '' : initials(name));
    a.setAttribute('aria-hidden', 'true');
    if (kind === 'agent') {
      const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      s.setAttribute('viewBox', '0 0 24 24');
      s.setAttribute('width', '18');
      s.setAttribute('height', '18');
      const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      p.setAttribute('d', 'M12 3v3M7 8h10a3 3 0 013 3v5a3 3 0 01-3 3H7a3 3 0 01-3-3v-5a3 3 0 013-3zM9.5 13h.01M14.5 13h.01M2 13v2M22 13v2');
      s.appendChild(p);
      a.appendChild(s);
    }
    return a;
  }

  function personNode(m) {
    const name = String(m.author_name || m.author || 'Someone');
    const art = el('article', `ch-msg ch-person${m.author === me() ? ' mine' : ''}`);
    art.setAttribute('aria-label', `${name} (person)`);
    const main = el('div', 'ch-main');
    main.appendChild(head(name, 'person', m.created_at));
    const p = el('p', 'ch-text');
    for (const seg of mentionSegments(m.content || '', agentNames())) {
      p.appendChild(seg.mention ? el('span', 'ch-mention', seg.text) : document.createTextNode(seg.text));
    }
    main.appendChild(p);
    const files = Array.isArray(m.files) ? m.files : [];
    if (files.length) main.appendChild(fileCards(files, { onOpen: onOpenFile || undefined }));
    art.append(avatar(name, 'person'), main);
    return art;
  }

  function agentNode(name) {
    const art = el('article', 'ch-msg ch-agent');
    const main = el('div', 'ch-main msg assistant');
    main.appendChild(head(name, 'agent', null));
    for (const c of ['activity-slot', 'md body', 'files-slot', 'error-slot', 'usage-slot']) main.appendChild(el('div', c));
    art.append(avatar(name, 'agent'), main);
    return art;
  }

  function answerModel(m) {
    const failed = m.status === 'failed';
    return {
      id: String(m.id),
      role: 'assistant',
      status: ['running', 'done', 'failed', 'canceled'].includes(m.status) ? m.status : 'done',
      content: typeof m.content === 'string' ? m.content : '',
      parts: Array.isArray(m.parts) ? m.parts : [],
      files: Array.isArray(m.files) ? m.files : [],
      note: null,
      error: failed ? { code: 'run_failed', message: typeof m.error === 'string' ? m.error : '' } : null,
    };
  }

  function items() {
    // The runner writes an agent's row when its turn starts (its place in the
    // thread); while the turn streams, its live copy is shown in that place.
    const out = [];
    const placed = new Set();
    for (const m of st.messages) {
      const mid = m.mention_id != null ? String(m.mention_id) : null;
      const t = m.author_kind === 'agent' && m.status === 'running' && mid ? st.live.get(mid) : null;
      if (t && !t.replaced) { out.push({ key: `l:${mid}`, kind: 'live', t }); placed.add(mid); continue; }
      out.push({ key: `m:${m.id}`, kind: m.author_kind === 'agent' ? 'agent' : 'person', m });
    }
    for (const [mid, t] of st.live) if (!t.replaced && !placed.has(mid)) out.push({ key: `l:${mid}`, kind: 'live', t });
    return out;
  }

  function renderLog() {
    const all = items();
    if (!all.length) {
      nodes.clear();
      list.replaceChildren(el('p', 'ch-empty', TEXTS.empty));
      return;
    }
    list.querySelector(':scope > .ch-empty')?.remove();
    const keep = new Set();
    let cursor = null;
    for (const it of all) {
      keep.add(it.key);
      let node = nodes.get(it.key);
      if (it.kind === 'person') {
        const sig = JSON.stringify([it.m.content, it.m.author_name, (it.m.files || []).map((f) => f.id), agentNames()]);
        if (!node || node._sig !== sig) {
          const fresh = personNode(it.m);
          fresh._sig = sig;
          if (node) node.replaceWith(fresh);
          node = fresh;
          nodes.set(it.key, node);
        }
      } else {
        const name = it.kind === 'live' ? it.t.agent : String(it.m.author_name || it.m.author || 'Agent');
        if (!node) { node = agentNode(name); nodes.set(it.key, node); }
        const model = it.kind === 'live' ? it.t.message : answerModel(it.m);
        const main = node.querySelector('.ch-main');
        updateAnswer(main, model, it.kind === 'live', name, { onOpenFile });
        main.setAttribute('aria-label', `${name} (agent)`);
        const time = it.kind === 'live' ? null : it.m.created_at;
        if (time && !node.querySelector('.ch-time')) {
          const t = timeOf(time);
          if (t) { const tm = el('time', 'ch-time', t); tm.dateTime = String(time); node.querySelector('.ch-head').appendChild(tm); }
        }
      }
      const next = cursor ? cursor.nextSibling : list.firstChild;
      if (next !== node) list.insertBefore(node, next);
      cursor = node;
    }
    for (const [k, n] of nodes) if (!keep.has(k)) { n.remove(); nodes.delete(k); }
  }

  // ---- the queue strip and the confirmation cards ----
  function reflectHeader() {
    const ch = st.channel;
    const n = Array.isArray(ch?.members) ? ch.members.length : 0;
    membersBtn.textContent = n ? `Members \u00b7 ${n}` : 'Members';
    membersBtn.setAttribute('aria-label', n ? `Members: ${n} people, ${(ch?.agents || []).length} agents` : 'Members');
    const text = typeof ch?.notice === 'string' && ch.notice.trim() ? ch.notice : TEXTS.notice;
    if (notice.textContent !== text) notice.textContent = text;
    members.update(ch);
  }

  const OPEN = new Set(['queued', 'awaiting_confirm', 'running']);
  function watch(list) {
    for (const m of Array.isArray(list) ? list : []) if (m && m.id != null && OPEN.has(m.status)) st.watched.add(String(m.id));
  }

  /** Scroll to the person's message a hand-off chain started from, and mark it for a moment. */
  function showMessage(id) {
    const node = nodes.get(`m:${id}`);
    if (!node) { notify(TEXTS.originGone, 'info'); return; }
    node.setAttribute('tabindex', '-1');
    node.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
    node.focus?.({ preventScroll: true });
    node.classList.add('ch-flash');
    setTimeout(() => node.classList.remove('ch-flash'), 1600);
  }

  let queueSig = '';
  let confirmSig = '';
  function reflectQueue() {
    watch(st.mentions);
    const text = queueText(st.mentions, st.watched);
    if (text !== queueSig) {
      queueSig = text;
      queue.textContent = text;
      queue.title = text; // cut with an ellipsis on a narrow screen
      queue.hidden = !text;
    }
    const mine = awaitingFor(st.mentions, me());
    const sig = JSON.stringify([mine.map((m) => [m.id, m.agent, m.handed_off_by, m.origin_message_id]), [...busyConfirm], (st.channel?.members || []).length]);
    if (sig === confirmSig) return;
    confirmSig = sig;
    confirms.replaceChildren();
    for (const m of mine) {
      const card = el('div', 'ch-confirm');
      card.setAttribute('role', 'group');
      const safeId = String(m.id).replace(/[^A-Za-z0-9_-]/g, '');
      const qid = `ch-confirm-q-${safeId}`;
      card.dataset.id = String(m.id);
      const handed = handOffText(m);
      if (handed) {
        const line = el('p', 'ch-confirm-handoff');
        const label = el('span', 'ch-confirm-handoff-text', handed);
        label.id = `ch-confirm-h-${safeId}`;
        line.appendChild(label);
        const origin = typeof m.origin_message_id === 'string' && m.origin_message_id ? m.origin_message_id : '';
        if (origin) {
          line.appendChild(document.createTextNode(' '));
          line.appendChild(button(TEXTS.showOrigin, 'ch-confirm-origin', () => showMessage(origin)));
        }
        card.appendChild(line);
        card.setAttribute('aria-labelledby', `${label.id} ${qid}`);
      } else {
        card.setAttribute('aria-labelledby', qid);
      }
      const q = el('p', 'ch-confirm-text', confirmText(m.agent, (st.channel?.members || []).length));
      q.id = qid;
      const row = el('div', 'ch-actions');
      const busy = busyConfirm.has(String(m.id));
      const run = button(TEXTS.run, 'btn small primary ch-confirm-run', () => answer(m, true));
      const no = button(TEXTS.decline, 'btn small ch-confirm-decline', () => answer(m, false));
      run.disabled = busy;
      no.disabled = busy;
      row.append(run, no);
      card.append(q, row);
      confirms.appendChild(card);
    }
  }

  async function answer(m, run) {
    const key = String(m.id);
    busyConfirm.add(key);
    reflectQueue();
    try {
      const res = await api.confirmMention(st.id, m.id, run);
      const status = res && typeof res === 'object' && typeof res.status === 'string' ? res.status : (run ? 'queued' : 'declined');
      // the stream may already have moved it on (running, done): never step back to queued
      const now = st.mentions.find((x) => String(x.id) === String(m.id))?.status;
      if (now === 'awaiting_confirm' || now == null) {
        st.mentions = mergeMentions(st.mentions, [{ ...(res && typeof res === 'object' ? res : {}), id: m.id, status }]);
      }
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || TEXTS.confirmFailed, 'error');
      if (e?.status === 409) refreshMentions();
    } finally {
      busyConfirm.delete(key);
      reflectQueue();
    }
  }

  function render() {
    if (renderQueued) return;
    renderQueued = true;
    queueMicrotask(() => {
      renderQueued = false;
      if (!st.id) return;
      reflectHeader();
      reflectQueue();
      renderLog();
      scrollToBottom();
    });
  }

  // ---- live events ----
  function liveTurn(mid) {
    let t = st.live.get(mid);
    if (!t) {
      const mention = st.mentions.find((x) => String(x.id) === mid);
      const row = st.messages.find((m) => m.mention_id != null && String(m.mention_id) === mid);
      t = { agent: String(mention?.agent || row?.author_name || row?.author || 'Agent'), message: { ...newAssistantMessage(), id: `live-${mid}` }, doneId: null, replaced: false };
      st.live.set(mid, t);
    }
    return t;
  }

  function dropLiveFor(message) {
    if (message.status === 'running') return; // the turn's own row at its start: the live copy stays
    for (const [mid, t] of st.live) {
      if ((message.mention_id != null && String(message.mention_id) === mid) || (t.doneId != null && String(t.doneId) === String(message.id))) st.live.delete(mid);
    }
  }

  function onEvent(ev, mySeq) {
    if (mySeq !== st.seq) return;
    const data = ev.data && typeof ev.data === 'object' ? ev.data : null;
    if (!data) return;
    if (ev.type === 'message') {
      if (data.id == null) return;
      st.messages = mergeMessages(st.messages, [data]);
      dropLiveFor(data);
      scheduleRead();
    } else if (ev.type === 'mention') {
      if (data.id == null) return;
      st.watched.add(String(data.id)); // it moved while this view was open
      st.mentions = mergeMentions(st.mentions, [data]);
      const t = st.live.get(String(data.id));
      if (t && FINISHED.has(data.status) && t.message.status === 'running') t.message = { ...t.message, status: data.status === 'failed' ? 'failed' : 'done' };
      onChannel?.({ id: st.id, status: st.mentions.some((m) => m.status === 'running') ? 'running' : 'idle' });
    } else if (TURN_EVENTS.has(ev.type) && data.mention_id != null) {
      const mid = String(data.mention_id);
      // the answer is already stored (its `message` event came first): no live copy again
      const stored = st.messages.some((m) => m.status !== 'running' && ((m.mention_id != null && String(m.mention_id) === mid)
        || (data.message_id != null && String(m.id) === String(data.message_id))));
      if (!st.live.has(mid) && (stored || ev.type === 'done')) {
        if (ev.type === 'done' || ev.type === 'error') catchUp(mySeq);
        return;
      }
      const t = liveTurn(mid);
      t.message = applyEvent(t.message, { type: ev.type, data });
      if (ev.type === 'done' || ev.type === 'error') {
        if (data.message_id != null) t.doneId = data.message_id;
        catchUp(mySeq);
      }
    } else return;
    render();
  }

  async function catchUp(mySeq) {
    try {
      const fresh = await api.listChannelMessages(st.id, lastPosition(st.messages));
      if (mySeq !== st.seq) return;
      const incoming = Array.isArray(fresh) ? fresh : [];
      st.messages = mergeMessages(st.messages, incoming);
      for (const m of incoming) dropLiveFor(m);
      render();
      scheduleRead();
    } catch { /* the next event or reconnect tries again */ }
  }

  async function refreshMentions() {
    const mySeq = st.seq;
    try {
      const ms = await api.listMentions(st.id);
      if (mySeq !== st.seq) return;
      st.mentions = Array.isArray(ms) ? ms.filter((m) => m && typeof m === 'object') : [];
      render();
    } catch { /* keep */ }
  }

  async function connect(mySeq) {
    let attempt = 0;
    while (mySeq === st.seq) {
      const ctrl = new AbortController();
      controller = ctrl;
      let got = false;
      try {
        await api.streamChannel(st.id, { signal: ctrl.signal, onEvent: (ev) => { got = true; onEvent(ev, mySeq); } });
      } catch (e) {
        if (ctrl.signal.aborted || mySeq !== st.seq) return;
        if (e?.status === 401) return;
        if (e?.status === 404) { gone(st.id, TEXTS.notFound); return; }
      }
      if (ctrl.signal.aborted || mySeq !== st.seq) return;
      if (got) attempt = 0;
      await sleep(reconnectMs[Math.min(attempt, reconnectMs.length - 1)]);
      attempt += 1;
      if (mySeq !== st.seq) return;
      await catchUp(mySeq);
      await refreshMentions();
    }
  }

  // ---- read marking ----
  function scheduleRead() {
    clearTimeout(readTimer);
    readTimer = setTimeout(() => {
      if (!shown || !st.id || !visible()) return;
      const pos = lastPosition(st.messages);
      if (pos <= st.lastRead) return;
      st.lastRead = pos;
      api.markChannelRead(st.id, pos).catch(() => {});
      onChannel?.({ id: st.id, unread: 0 });
    }, readDelay);
  }
  document.addEventListener('visibilitychange', () => { if (shown && visible()) scheduleRead(); });

  // ---- sending ----
  async function send(text, files) {
    if (!st.id) return;
    const id = st.id;
    composer.setDisabled(true);
    try {
      const res = await api.postChannelMessage(id, { text, files });
      if (st.id !== id) return;
      if (res?.message && res.message.id != null) st.messages = mergeMessages(st.messages, [res.message]);
      if (Array.isArray(res?.mentions)) {
        const fresh = res.mentions.filter((m) => m && m.id != null);
        for (const m of fresh) st.watched.add(String(m.id));
        st.mentions = mergeMentions(st.mentions, fresh
          .map((m) => ({ requested_by: me(), message_id: res.message?.id, depth: 0, ...m })));
      }
      stick = true;
      render();
      scheduleRead();
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || TEXTS.sendFailed, 'error');
      composer.setText(text);
    } finally {
      composer.setDisabled(false);
    }
  }

  function gone(id, text) {
    if (text) notify(text, 'error');
    close();
    onGone?.(id);
  }

  // ---- open / close ----
  function close() {
    st.seq += 1;
    shown = false;
    controller?.abort();
    controller = null;
    clearTimeout(readTimer);
    members.close();
    st.id = null;
    st.channel = null;
    st.messages = [];
    st.mentions = [];
    st.watched.clear();
    st.live.clear();
    nodes.clear();
    list.replaceChildren();
    confirms.replaceChildren();
    queue.hidden = true;
    queueSig = '';
    confirmSig = '';
    view.hidden = true;
  }

  async function open(id) {
    if (st.id === id && shown) return;
    close();
    const mySeq = st.seq;
    st.id = id;
    shown = true;
    view.hidden = false;
    list.replaceChildren(el('p', 'page-loading', 'Loading\u2026'));
    try {
      const [detail, msgs, ments] = await Promise.all([api.getChannel(id), api.listChannelMessages(id), api.listMentions(id)]);
      if (mySeq !== st.seq) return;
      st.channel = detail && typeof detail === 'object' ? detail : { id, name: '', members: [], agents: [] };
      st.messages = mergeMessages([], Array.isArray(msgs) ? msgs : []);
      st.mentions = Array.isArray(ments) ? ments.filter((m) => m && typeof m === 'object') : [];
    } catch (e) {
      if (mySeq !== st.seq) return;
      if (e?.status === 404) { gone(id, TEXTS.notFound); return; }
      list.replaceChildren(el('p', 'page-error', e?.status === 401 ? TEXTS.loadFailed : (e?.detail || TEXTS.loadFailed)));
      return;
    }
    onChannel?.(st.channel);
    list.replaceChildren();
    stick = true;
    render();
    await Promise.resolve();
    scrollToBottom(true);
    scheduleRead();
    composer.focus();
    connect(mySeq);
  }

  // ---- create and join ----
  const createDlg = document.createElement('dialog');
  createDlg.className = 'confirm channel-create';
  createDlg.setAttribute('aria-labelledby', 'channel-create-title');
  const cForm = el('form');
  const cTitle = el('h3', null, 'New channel');
  cTitle.id = 'channel-create-title';
  const cText = el('p', null, 'A channel is a conversation of several people and agents. You can add them once it exists.');
  const cLabel = el('label', 'field');
  cLabel.appendChild(el('span', 'field-label', 'Name'));
  const cInput = document.createElement('input');
  cInput.className = 'ch-create-name';
  cInput.maxLength = 120;
  cInput.autocomplete = 'off';
  cLabel.appendChild(cInput);
  const cErr = el('p', 'field-error');
  cErr.hidden = true;
  const cRow = el('div', 'confirm-actions');
  const cCancel = button('Cancel', 'btn', () => createDlg.close());
  const cOk = el('button', 'btn primary', 'Create');
  cOk.type = 'submit';
  cRow.append(cCancel, cOk);
  cForm.append(cTitle, cText, cLabel, cErr, cRow);
  createDlg.appendChild(cForm);
  document.body.appendChild(createDlg);
  let onCreated = null;
  cForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const problem = validateChannelName(cInput.value);
    cErr.textContent = problem;
    cErr.hidden = !problem;
    if (problem) { cInput.focus(); return; }
    cOk.disabled = true;
    try {
      const created = await api.createChannel(cInput.value.trim());
      createDlg.close();
      onCreated?.(created);
    } catch (ex) {
      if (ex?.status !== 401) { cErr.textContent = ex?.detail || TEXTS.createFailed; cErr.hidden = false; }
    } finally { cOk.disabled = false; }
  });

  return {
    el: view,
    open,
    close,
    currentId: () => st.id,
    members,
    /** Ask for a name and create the channel; `then(channel)` after the 201. */
    newChannel(then) {
      onCreated = then;
      cInput.value = '';
      cErr.hidden = true;
      createDlg.showModal();
      cInput.focus();
    },
    /** POST /channels/join {token} -> the channel, or null (the refusal shown). */
    async join(token) {
      try {
        return await api.joinChannel(token);
      } catch (e) {
        if (e?.status !== 401) notify(e?.detail || TEXTS.joinFailed, 'error');
        return null;
      }
    },
    /** State for tests. */
    state: () => st,
  };
}
