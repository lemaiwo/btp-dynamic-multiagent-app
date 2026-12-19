// The Routines page (#/routines): the user's scheduled prompts. A row shows
// the name, the agent, the schedule and the next run in local time, the last
// run with its status worded (fixed texts for the error codes and for a
// routine switched off after failures) and a link that opens the
// conversation of the last run; an on/off switch PUTs the routine, "Run now"
// starts it (202: the row shows running), Edit opens the editor, Delete asks
// first. While a routine runs and the page is shown (and the tab not
// hidden), the list is read again every `pollMs` (5 s). "New routine" is
// disabled at the limit. Everything of the server is inserted as text.

import * as api from '../api.js';
import { TEXTS, scheduleText, formatWhen, lastRunText, bodyOf, anyRunning, localOffset } from '../routines.js';
import { createRoutineEditor } from './routineEditor.js';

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

const DEFAULT_MAX = 5;

/**
 * createRoutinesPage(root, {notify, getMax, offset, now, pollMs, editor, onRunFinished})
 * -> {load(), show(), hide(), data()}
 * `getMax()` is `/me`'s `max_routines`; `offset` / `now` make the local time
 * deterministic in tests; `onRunFinished()` when a run seen running has ended
 * (its conversation exists now).
 */
export function createRoutinesPage(root, { notify, getMax, offset = localOffset, now = () => new Date(), pollMs = 5000, editor = null, onRunFinished = null }) {
  const data = { routines: [], catalog: null, mine: [], loaded: false, error: null };
  let shown = false;
  let timer = null;
  let loadSeq = 0;
  const busy = new Set(); // ids with a toggle or Run now in flight
  const max = () => {
    const n = Number(getMax?.());
    return Number.isInteger(n) && n > 0 ? n : DEFAULT_MAX;
  };
  const ed = editor || createRoutineEditor({ notify, offset, now, onSaved: () => load() });

  // ---- static frame ----
  const page = el('div', 'agents-page routines-page');
  page.hidden = true;
  const head = el('div', 'page-head');
  const back = el('a', 'back-link', '← Back to chat');
  back.href = '#/';
  const title = el('h2', 'page-title', 'Routines');
  const intro = el('p', 'page-intro', 'A prompt that runs by itself, every day or every week; each run starts a new conversation with the answer.');
  const hint = el('p', 'routine-hint', TEXTS.hint);
  head.append(back, title, intro, hint);
  const bar = el('div', 'page-bar');
  const actions = el('div', 'page-actions');
  const newBtn = button('New routine', 'btn primary routine-new', () => openEditor(null));
  const limit = el('p', 'routine-limit', TEXTS.limit);
  limit.id = 'routine-limit';
  limit.hidden = true;
  actions.append(newBtn);
  bar.append(actions, limit);
  const panel = el('div', 'routine-list');
  page.append(head, bar, panel);
  root.appendChild(page);

  // ---- delete confirm ----
  const confirm = document.createElement('dialog');
  confirm.className = 'confirm routine-delete';
  confirm.setAttribute('aria-labelledby', 'routine-delete-title');
  const cTitle = el('h3', null, 'Delete this routine?');
  cTitle.id = 'routine-delete-title';
  const cText = el('p');
  const cRow = el('div', 'confirm-actions');
  let pendingDelete = null;
  const cCancel = button('Cancel', 'btn', () => { pendingDelete = null; confirm.close(); });
  const cOk = button('Delete', 'btn danger', () => { const fn = pendingDelete; pendingDelete = null; confirm.close(); if (fn) fn(); });
  cRow.append(cCancel, cOk);
  confirm.append(cTitle, cText, cRow);
  document.body.appendChild(confirm);

  // ---- data ----
  async function load() {
    const mySeq = ++loadSeq;
    clearTimeout(timer);
    timer = null;
    try {
      const [routines, catalog, mine] = await Promise.all([
        api.listRoutines(),
        data.catalog ? Promise.resolve(data.catalog) : api.getCatalog('basic'),
        data.loaded ? Promise.resolve(data.mine) : api.listMyAgents(),
      ]);
      if (mySeq !== loadSeq) return;
      const wasRunning = new Set(data.routines.filter((r) => r.last_status === 'running').map((r) => r.id));
      data.routines = Array.isArray(routines) ? routines.filter((r) => r && typeof r === 'object') : [];
      // a run that ended made a conversation: the sidebar may want to know
      if (data.routines.some((r) => wasRunning.has(r.id) && r.last_status !== 'running')) onRunFinished?.();
      data.catalog = catalog && typeof catalog === 'object' ? catalog : { agents: [], orchestrator: null };
      data.mine = Array.isArray(mine) ? mine : [];
      data.loaded = true;
      data.error = null;
    } catch (e) {
      if (mySeq !== loadSeq) return;
      if (e?.status !== 401) data.error = 'The routines could not be loaded.';
    }
    render();
    schedulePoll();
  }

  /** The catalogue and the user's agents are read again when the page opens (they may have changed). */
  function refreshLists() { data.catalog = null; data.loaded = false; }

  const visible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden';
  function schedulePoll() {
    clearTimeout(timer);
    timer = null;
    if (!shown || !anyRunning(data.routines)) return;
    timer = setTimeout(() => {
      timer = null;
      if (!shown) return;
      if (!visible()) return; // picked up again by visibilitychange
      load();
    }, pollMs);
  }
  document.addEventListener('visibilitychange', () => { if (shown && visible() && !timer && anyRunning(data.routines)) load(); });

  // ---- rendering ----
  function render() {
    const full = data.routines.length >= max();
    newBtn.disabled = !data.loaded || full;
    limit.hidden = !full;
    if (full) newBtn.setAttribute('aria-describedby', limit.id); else newBtn.removeAttribute('aria-describedby');
    panel.replaceChildren();
    if (data.error) {
      const p = el('p', 'page-error', data.error);
      p.setAttribute('role', 'alert');
      panel.append(p, button('Try again', 'btn', () => load()));
      return;
    }
    if (!data.loaded) { panel.appendChild(el('p', 'page-loading', 'Loading…')); return; }
    const sec = el('section', 'list-section mine');
    const sh = el('div', 'section-head');
    sh.append(el('h3', null, 'Mine'), el('span', 'section-count', `${data.routines.length} of ${max()}`));
    sec.appendChild(sh);
    if (!data.routines.length) {
      const empty = el('div', 'empty-list');
      empty.appendChild(el('p', 'empty-title', 'No routines yet.'));
      empty.appendChild(el('p', 'empty-sub', 'A routine asks an agent the same question every day or every week, for example a morning summary.'));
      empty.appendChild(button('Create your first routine', 'btn primary', () => openEditor(null)));
      sec.appendChild(empty);
    } else {
      const ul = el('ul', 'rows');
      for (const r of data.routines) ul.appendChild(row(r));
      sec.appendChild(ul);
    }
    panel.appendChild(sec);
  }

  function row(r) {
    const li = el('li', 'row routine-row');
    li.dataset.id = String(r.id);
    const main = el('div', 'row-main');
    main.appendChild(el('span', 'row-name', String(r.name ?? '')));
    const meta = el('span', 'row-meta');
    meta.append(el('span', 'routine-agent', String(r.agent_name || 'Orchestrator')), el('span', 'sep', '·'),
      el('span', 'routine-schedule', scheduleText(r.schedule, offset, now())));
    main.appendChild(meta);
    const next = r.enabled === true
      ? `Next run: ${formatWhen(r.next_run_at, { now: now(), offset }) || 'not scheduled yet'}`
      : 'Next run: none (switched off)';
    main.appendChild(el('span', 'routine-next', next));
    const last = lastRunText(r);
    const lastEl = el('span', `routine-last tone-${last.tone}`);
    // a run time without a status (switched on again after a switch-off) still shows when it ran
    const when = r.last_status !== 'running' && r.last_run_at ? formatWhen(r.last_run_at, { now: now(), offset }) : '';
    lastEl.appendChild(el('span', 'routine-status', `Last run: ${[last.text, when].filter(Boolean).join(' · ')}`));
    if (last.detail) lastEl.appendChild(el('span', 'routine-detail', last.detail));
    if (r.last_conversation_id && r.last_status !== 'running') {
      const a = el('a', 'routine-open', 'Open the answer');
      a.href = `#/c/${encodeURIComponent(String(r.last_conversation_id))}`;
      lastEl.appendChild(a);
    }
    main.appendChild(lastEl);
    li.appendChild(main);

    const act = el('div', 'row-actions');
    const sw = el('label', 'routine-switch');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.className = 'switch routine-toggle';
    box.setAttribute('role', 'switch');
    box.checked = r.enabled === true;
    box.disabled = busy.has(r.id);
    box.setAttribute('aria-label', `Run ${r.name} on schedule`);
    box.addEventListener('change', () => toggle(r, box.checked));
    sw.append(box, el('span', null, 'On'));
    const running = r.last_status === 'running';
    const run = button(running ? 'Running…' : 'Run now', 'btn small routine-run', () => runNow(r));
    run.disabled = running || busy.has(r.id);
    act.append(sw, run,
      button('Edit', 'btn small ghost routine-edit', () => openEditor(r)),
      button('Delete', 'btn small ghost danger-text routine-delete-btn', () => askDelete(r)));
    li.appendChild(act);
    return li;
  }

  function replace(id, fresh) {
    data.routines = data.routines.map((x) => (x.id === id ? fresh : x));
  }

  // ---- actions ----
  async function toggle(r, on) {
    busy.add(r.id);
    render();
    try {
      const fresh = await api.updateRoutine(r.id, bodyOf(r, { enabled: on }));
      if (fresh && typeof fresh === 'object') replace(r.id, fresh);
      notify(on ? 'Routine switched on.' : 'Routine switched off.');
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || 'The routine could not be changed.', 'error');
    } finally {
      busy.delete(r.id);
      render(); // a refused change shows the stored state again
      schedulePoll();
    }
  }

  async function runNow(r) {
    busy.add(r.id);
    render();
    try {
      await api.runRoutine(r.id);
      replace(r.id, { ...r, last_status: 'running' });
      notify('The routine is running; its answer opens as a new conversation.');
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || 'The routine could not be started.', 'error');
    } finally {
      busy.delete(r.id);
      render();
      schedulePoll();
    }
  }

  function askDelete(r) {
    cText.textContent = `“${String(r.name ?? '')}” is removed. The conversations of its earlier runs stay.`;
    pendingDelete = async () => {
      try {
        await api.deleteRoutine(r.id);
        notify('Routine deleted.');
      } catch (e) {
        if (e?.status !== 401) notify(e?.status === 404 ? 'That routine no longer exists.' : 'The routine could not be deleted.', 'error');
      }
      await load();
    };
    confirm.showModal();
    cCancel.focus();
  }

  function openEditor(r) {
    if (!r && data.routines.length >= max()) return;
    const taken = new Set(data.routines.filter((x) => !r || x.id !== r.id).map((x) => String(x.name || '').toLowerCase()));
    ed.open({ routine: r, catalog: data.catalog, mine: data.mine, taken });
  }

  return {
    load,
    show() { shown = true; page.hidden = false; refreshLists(); render(); return load(); },
    hide() {
      shown = false; page.hidden = true; clearTimeout(timer); timer = null;
      // leaving the page closes what it opened
      if (ed.isOpen()) ed.close();
      if (confirm.open) { pendingDelete = null; confirm.close(); }
    },
    data: () => data,
  };
}
