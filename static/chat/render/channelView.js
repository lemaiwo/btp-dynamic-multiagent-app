// The channel view (#/ch/<id>): the fixed visibility notice, the queue strip
// ("Running: @x · Waiting: @y"), the thread (people and agents, each with an
// author label and a person / agent marker; an agent's answer is rendered
// like a chat answer with its tool activity), the confirmation card for the
// person who mentioned an agent that acts in SAP as them, and the composer with
// the @mention autocomplete. Opens on the newest 200 messages; "Show earlier
// messages" (or scrolling to the top) reads the 200 before the oldest one.
// A mention can be stopped by its requester or the channel owner. Live through
// GET .../stream (reconnected with a catch-up read when it ends; closed while
// the page is idle or hidden, see idle.js); read up to the newest message while shown.
// Everything of the server and the model is text, or goes through the
// DOMPurify markdown path of render/messages.js.

import * as api from '../api.js';
import {
  TEXTS, queueText, confirmText, awaitingFor, handOffText, mergeMessages, mergeMentions, lastPosition,
  mentionSegments, initials, timeOf, validateChannelName, hasEarlier, firstPosition, canStop, stoppedText,
  reconnectDelay, membersLabel,
  CHANNEL_PAGE,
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
/** A stream open at least this long counts as working (the reconnect back-off starts again). */
const STABLE_STREAM_MS = 10000;
const TURN_EVENTS = new Set(['text', 'tool', 'agent', 'file', 'note', 'usage', 'done', 'error']);
const FINISHED = new Set(['done', 'failed', 'declined', 'skipped']);
/** A catch-up reads at most this many pages of `?after=`; beyond it the newest page is read afresh. */
export const CATCH_UP_PAGES = 10;
/** A stored row that only carries a note (a timeout note, a file that is gone): not the answer itself. */
const noteOnly = (m) => !m.content && Array.isArray(m.parts) && m.parts.length > 0 && m.parts.every((p) => p?.type === 'note');

/**
 * createChannelView(mount, {notify, getMe, getLimits, onChannel, onGone, onOpenFile, idle, backoff, readDelay})
 * -> {el, open(id), close(), join(token), currentId(), newChannel(), members, focusComposer()}
 * `onChannel(detail | {id, unread})` keeps the sidebar and the title in step;
 * `onGone(id)` when the channel is gone for this user (left, deleted, 404);
 * `onOpenFile(file)` opens a file card in the viewer; `idle` (idle.js's watch,
 * optional) closes the live stream while the page is idle and reopens it on input.
 */
export function createChannelView(mount, {
  notify, getMe, getLimits = () => ({}), onChannel = null, onGone = null, onOpenFile = null, idle = null,
  backoff = reconnectDelay, readDelay = 600,
}) {
  // `watched`: the mentions this view saw open; only their outcomes go into the queue strip.
  // `earlier`: the oldest page loaded came back full (there may be more before it).
  const st = {
    id: null, channel: null, messages: [], mentions: [], live: new Map(), seq: 0, lastRead: 0, watched: new Set(),
    earlier: false, loadingEarlier: false, paused: false,
  };
  let controller = null;
  let streamGen = 0; // one live stream loop at a time: a pause or a new loop ends the old one
  let readTimer = null;
  let shown = false;
  let armed = false; // the thread was shown once: scrolling to the top may load earlier messages
  let renderQueued = false;
  const busyConfirm = new Set();
  const busyStop = new Set();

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
  const stops = el('div', 'ch-stops');
  stops.setAttribute('role', 'group');
  stops.setAttribute('aria-label', 'Stop a mention');
  stops.hidden = true;
  const membersBtn = button('Members', 'btn small ch-members-btn', () => { if (st.channel) members.open(st.channel); });
  membersBtn.setAttribute('aria-haspopup', 'dialog');
  bar.append(queue, stops, membersBtn);
  topCol.append(notice, bar);
  top.appendChild(topCol);
  const log = el('section', 'log ch-log');
  log.setAttribute('role', 'log');
  log.setAttribute('aria-live', 'polite');
  log.setAttribute('aria-label', 'Channel messages');
  const earlierRow = el('div', 'column ch-earlier');
  earlierRow.hidden = true;
  const earlierBtn = button(TEXTS.earlier, 'btn small ch-earlier-btn', () => loadEarlier());
  earlierRow.appendChild(earlierBtn);
  const list = el('div', 'column ch-messages');
  log.append(earlierRow, list);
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
  log.addEventListener('scroll', () => {
    stick = log.scrollHeight - log.scrollTop - log.clientHeight < 96;
    // scrolled to the top of a thread taller than the view: the page before it
    if (armed && st.earlier && !st.loadingEarlier && log.scrollTop <= 40 && log.scrollHeight > log.clientHeight) loadEarlier();
  });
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
    const h = head(name, 'agent', null);
    // Stop on the running answer (its requester and the owner); the mention is the node's `_mid`
    const stopBtn = button(TEXTS.stop, 'btn small ch-stop', () => {
      const m = st.mentions.find((x) => art._mid != null && String(x.id) === art._mid);
      if (m) stop(m);
    });
    stopBtn.setAttribute('aria-label', `Stop @${name}`);
    stopBtn.hidden = true;
    h.appendChild(stopBtn);
    main.appendChild(h);
    for (const c of ['activity-slot', 'md body', 'files-slot', 'error-slot', 'usage-slot']) main.appendChild(el('div', c));
    const outcome = el('p', 'ch-outcome');
    outcome.setAttribute('role', 'status');
    outcome.hidden = true;
    main.appendChild(outcome);
    art.append(avatar(name, 'agent'), main);
    return art;
  }

  /** The fixed text of a stopped turn ('canceled', 'timeout'), from its mention or its row; '' otherwise. */
  function stoppedOf(mid, row) {
    const m = mid != null ? st.mentions.find((x) => String(x.id) === String(mid)) : null;
    if (m && m.status === 'failed') return stoppedText(m.error);
    return row && row.status === 'failed' ? stoppedText(row.error) : '';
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
    const stoppedShown = new Set(); // the stopped line once per mention, on its answer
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
        const mid = it.kind === 'live' ? it.key.slice(2) : (it.m.mention_id != null ? String(it.m.mention_id) : null);
        node._mid = mid;
        const stopped = stoppedOf(mid, it.kind === 'live' ? null : it.m);
        let model = it.kind === 'live' ? it.t.message : answerModel(it.m);
        // a stopped turn keeps what it wrote; the fixed outcome line says why it ended
        if (stopped) model = { ...model, status: 'done', error: null };
        const main = node.querySelector('.ch-main');
        updateAnswer(main, model, it.kind === 'live' && !stopped, name, { onOpenFile });
        main.setAttribute('aria-label', `${name} (agent)`);
        const outcome = node.querySelector('.ch-outcome');
        const line = stopped && !stoppedShown.has(mid) && (it.kind === 'live' || !noteOnly(it.m)) ? stopped : '';
        if (line) stoppedShown.add(mid);
        if (outcome.textContent !== line) outcome.textContent = line;
        outcome.hidden = !line;
        const mention = mid != null ? st.mentions.find((x) => String(x.id) === mid) : null;
        const stopBtn = node.querySelector('.ch-stop');
        stopBtn.hidden = !(mention && mention.status === 'running' && canStop(mention, me(), st.channel));
        stopBtn.disabled = busyStop.has(String(mid));
        const time = it.kind === 'live' ? null : it.m.created_at;
        if (time && !node.querySelector('.ch-time')) {
          const t = timeOf(time);
          if (t) { const tm = el('time', 'ch-time', t); tm.dateTime = String(time); node.querySelector('.ch-head').insertBefore(tm, stopBtn); }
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
    membersBtn.setAttribute('aria-label', membersLabel(n, (ch?.agents || []).length));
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
  let stopSig = '';
  const STOP_WORDS = { running: 'running', queued: 'queued', awaiting_confirm: 'waiting for confirmation' };
  function reflectStops() {
    const mine = st.mentions.filter((m) => canStop(m, me(), st.channel));
    const sig = JSON.stringify([mine.map((m) => [m.id, m.agent, m.status]), [...busyStop]]);
    if (sig === stopSig) return;
    stopSig = sig;
    stops.replaceChildren();
    for (const m of mine) {
      const agent = String(m.agent || 'agent');
      const b = button(`${TEXTS.stop} @${agent}`, 'btn small ch-stop-mention', () => stop(m));
      b.dataset.id = String(m.id);
      b.setAttribute('aria-label', `Stop @${agent} (${STOP_WORDS[m.status] || m.status})`);
      b.disabled = busyStop.has(String(m.id));
      stops.appendChild(b);
    }
    stops.hidden = !mine.length;
  }

  function reflectQueue() {
    watch(st.mentions);
    const text = queueText(st.mentions, st.watched);
    if (text !== queueSig) {
      queueSig = text;
      queue.textContent = text;
      queue.title = text; // cut with an ellipsis on a narrow screen
      queue.hidden = !text;
    }
    reflectStops();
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

  /** POST .../cancel: the mention ends as failed / canceled; a 409 (already ended) shows the server's text. */
  async function stop(m) {
    const key = String(m.id);
    if (busyStop.has(key) || !st.id) return;
    const mySeq = st.seq;
    busyStop.add(key);
    render();
    try {
      const res = await api.cancelMention(st.id, m.id);
      if (mySeq !== st.seq) return;
      st.watched.add(key);
      const out = res && typeof res === 'object' ? res : {};
      st.mentions = mergeMentions(st.mentions, [{ ...out, id: m.id, status: typeof out.status === 'string' ? out.status : 'failed',
        error: typeof out.error === 'string' ? out.error : 'canceled' }]);
    } catch (e) {
      if (mySeq !== st.seq) return;
      if (e?.status !== 401) notify(e?.detail || TEXTS.stopFailed, 'error');
      if (e?.status === 409) refreshMentions();
    } finally {
      busyStop.delete(key);
      if (mySeq === st.seq) render();
    }
  }

  function paint() {
    if (!st.id) return;
    reflectHeader();
    reflectQueue();
    renderLog();
    scrollToBottom();
  }

  function render() {
    if (renderQueued) return;
    renderQueued = true;
    queueMicrotask(() => {
      renderQueued = false;
      paint();
    });
  }

  // ---- earlier messages ----
  function reflectEarlier() {
    earlierRow.hidden = !st.earlier;
    earlierBtn.disabled = st.loadingEarlier;
    const label = st.loadingEarlier ? TEXTS.earlierLoading : TEXTS.earlier;
    if (earlierBtn.textContent !== label) earlierBtn.textContent = label;
  }

  /** GET .../messages?before=<the oldest loaded position>: prepended, the scroll position kept. */
  async function loadEarlier() {
    if (!st.id || !st.earlier || st.loadingEarlier) return;
    const before = firstPosition(st.messages);
    if (!before) { st.earlier = false; reflectEarlier(); return; }
    const mySeq = st.seq;
    const hadFocus = document.activeElement === earlierBtn;
    st.loadingEarlier = true;
    reflectEarlier();
    try {
      const page = await api.listChannelMessagesBefore(st.id, before);
      if (mySeq !== st.seq) return;
      const got = (Array.isArray(page) ? page : []).filter((m) => m && m.id != null);
      st.earlier = hasEarlier(got);
      if (got.length) {
        const fromBottom = log.scrollHeight - log.scrollTop; // the same message stays in view
        log.setAttribute('aria-busy', 'true'); // not announced as 200 new messages
        st.messages = mergeMessages(got, st.messages);
        stick = false;
        paint();
        log.scrollTop = log.scrollHeight - fromBottom;
        log.removeAttribute('aria-busy');
      }
      if (hadFocus && !st.earlier) {
        // the button goes: focus the oldest message instead of the page
        const first = got.length ? nodes.get(`m:${got[0].id}`) : null;
        if (first) { first.setAttribute('tabindex', '-1'); first.focus?.({ preventScroll: true }); }
      }
    } catch (e) {
      if (mySeq !== st.seq) return;
      if (e?.status !== 401) notify(e?.detail || TEXTS.earlierFailed, 'error');
    } finally {
      if (mySeq === st.seq) { st.loadingEarlier = false; reflectEarlier(); }
    }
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

  /**
   * GET ?after=<newest loaded> page by page until a short page; after CATCH_UP_PAGES full
   * pages the gap is too long to fill: the newest page is read afresh instead (no hole, and
   * the read marker never passes messages that were not shown).
   */
  async function catchUp(mySeq) {
    try {
      let full = true;
      for (let i = 0; i < CATCH_UP_PAGES && full; i++) {
        const fresh = await api.listChannelMessages(st.id, lastPosition(st.messages));
        if (mySeq !== st.seq) return;
        const incoming = (Array.isArray(fresh) ? fresh : []).filter((m) => m && m.id != null);
        full = incoming.length >= CHANNEL_PAGE;
        st.messages = mergeMessages(st.messages, incoming);
        for (const m of incoming) dropLiveFor(m);
      }
      if (full) {
        const newest = await api.listChannelMessages(st.id);
        if (mySeq !== st.seq) return;
        const page = (Array.isArray(newest) ? newest : []).filter((m) => m && m.id != null);
        st.messages = mergeMessages([], page);
        for (const m of page) dropLiveFor(m);
        st.earlier = hasEarlier(page);
        reflectEarlier();
      }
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

  /**
   * The live stream, reconnected when it ends. `catchUp` (a resume): read what was missed once
   * the subscription is answered, so nothing stored before it opened is lost. Every new
   * subscription replays the running turns' events: the live copies are forgotten first.
   */
  async function connect(mySeq, { catchUp: missed = false } = {}) {
    controller?.abort(); // one stream at a time
    controller = null;
    const gen = ++streamGen;
    const live = () => mySeq === st.seq && gen === streamGen && !st.paused;
    let attempt = 0;
    let needCatchUp = missed;
    while (live()) {
      const ctrl = new AbortController();
      controller = ctrl;
      let got = false;
      let openedAt = 0;
      const opened = () => {
        openedAt = Date.now();
        if (!live()) return;
        st.live.clear(); // the replay rebuilds them
        render();
        if (needCatchUp) { needCatchUp = false; catchUp(mySeq).then(() => refreshMentions()); }
      };
      try {
        await api.streamChannel(st.id, {
          signal: ctrl.signal,
          onOpen: opened,
          onEvent: (ev) => { if (!live()) return; got = true; onEvent(ev, mySeq); },
        });
      } catch (e) {
        if (ctrl.signal.aborted || !live()) return;
        if (e?.status === 401) return;
        if (e?.status === 404) { gone(st.id, TEXTS.notFound); return; }
      }
      if (ctrl.signal.aborted || !live()) return;
      // the back-off starts again only after a stream that worked: it delivered an event or stayed
      // open a while (one that opens and ends at once, e.g. a proxy in front of a stopped server, does not)
      if (openedAt && (got || Date.now() - openedAt >= STABLE_STREAM_MS)) attempt = 0;
      await sleep(backoff(attempt));
      attempt += 1;
      if (!live()) return;
      needCatchUp = true; // read what was missed once the next subscription is answered
    }
  }

  // ---- the idle rule: no stream while the page is idle or hidden ----
  function pause() {
    st.paused = true;
    streamGen += 1;
    controller?.abort();
    controller = null;
  }
  function resume() {
    st.paused = false;
    // subscribe first, then GET ?after= what was missed: a message stored in between is not lost
    connect(st.seq, { catchUp: true });
  }
  idle?.onIdle(() => { if (shown && st.id && !st.paused) pause(); });
  idle?.onWake(() => { if (shown && st.id && st.paused && idle.active()) resume(); });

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
    streamGen += 1;
    shown = false;
    armed = false;
    controller?.abort();
    controller = null;
    st.earlier = false;
    st.loadingEarlier = false;
    st.paused = false;
    busyStop.clear();
    stopSig = '';
    stops.replaceChildren();
    stops.hidden = true;
    reflectEarlier();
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
      // the newest page; a full one may have more before it
      st.messages = mergeMessages([], Array.isArray(msgs) ? msgs : []);
      st.earlier = hasEarlier(msgs);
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
    reflectEarlier();
    armed = true;
    if (idle && !idle.active()) { st.paused = true; return; } // opened while idle: the next input connects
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
    focusComposer: () => composer.focus(),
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
      members.close(); // the channel opened by the link starts without the panel of the one before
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
