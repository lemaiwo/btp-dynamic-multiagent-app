// The Memory page (#/memory): what the agents remember about the user. On top
// the switch "Remember things between conversations" (PUT .../settings) and
// "Forget everything" (asked first). Then one section per scope of
// GET /my/memory: "About me" (the shared notes every agent reads) first, then
// one per agent with its name ("Agent no longer exists" when it is gone). A
// section counts its notes ("12 of 50"), lists them (title, summary, who wrote
// it last and when), opens one in the editor, adds one ("Add a note",
// disabled with a hint at the limit) and deletes all of its notes (asked
// first). `show(noteId)` opens that note once the list is read (the link of a
// saved-to-memory line); a note the list no longer holds is not requested, the
// page's message line says "This note no longer exists." instead. Everything
// of the server is inserted as text.

import * as api from '../api.js';
import { formatWhen, localOffset } from '../routines.js';
import { TEXTS, normalizeMemory, totalNotes, byText, fullText, countText, scopeView, deleteNoteText } from '../memory.js';
import { createMemoryEditor } from './memoryEditor.js';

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

let seqIds = 0;

/**
 * createMemoryPage(root, {notify, now, offset, editor}) -> {load, show(noteId), hide, data}
 * `now` / `offset` make the times deterministic in tests.
 */
export function createMemoryPage(root, { notify, now = () => new Date(), offset = localOffset, editor = null }) {
  const data = { memory: null, error: null, loaded: false };
  let shown = false;
  let loadSeq = 0;
  let switching = false;

  // ---- static frame ----
  const page = el('div', 'agents-page memory-page');
  page.hidden = true;
  const head = el('div', 'page-head');
  const back = el('a', 'back-link', '← Back to chat');
  back.href = '#/';
  head.append(back, el('h2', 'page-title', 'Memory'), el('p', 'page-intro', TEXTS.intro));
  const bar = el('div', 'page-bar memory-bar');
  const sw = el('label', 'memory-switch');
  const box = document.createElement('input');
  box.type = 'checkbox';
  box.className = 'switch memory-toggle';
  box.setAttribute('role', 'switch');
  box.disabled = true;
  box.addEventListener('change', () => toggle(box.checked));
  sw.append(box, el('span', null, TEXTS.switch_label));
  const actions = el('div', 'page-actions');
  const forgetBtn = button(TEXTS.forget_ok, 'btn ghost danger-text memory-forget', () => askForget());
  forgetBtn.disabled = true;
  actions.append(forgetBtn);
  bar.append(sw, actions);
  const offHint = el('p', 'memory-off', TEXTS.off_hint);
  offHint.hidden = true;
  offHint.setAttribute('role', 'status');
  // the page's message line: a note asked for (a saved line's link) that no longer exists
  const message = el('p', 'memory-message');
  message.hidden = true;
  message.setAttribute('role', 'status');
  const panel = el('div', 'memory-list');
  page.append(head, bar, offHint, message, panel);
  function setMessage(text) {
    message.textContent = text || '';
    message.hidden = !text;
  }
  root.appendChild(page);

  // ---- one confirm dialog for every "are you sure" ----
  const confirm = document.createElement('dialog');
  confirm.className = 'confirm memory-confirm';
  confirm.setAttribute('aria-labelledby', 'memory-confirm-title');
  const cTitle = el('h3');
  cTitle.id = 'memory-confirm-title';
  const cText = el('p');
  const cRow = el('div', 'confirm-actions');
  let pending = null;
  const cCancel = button('Cancel', 'btn', () => { pending = null; confirm.close(); });
  const cOk = button(TEXTS.delete_ok, 'btn danger', () => { const fn = pending; pending = null; confirm.close(); if (fn) fn(); });
  cRow.append(cCancel, cOk);
  confirm.append(cTitle, cText, cRow);
  document.body.appendChild(confirm);
  /** Ask first: Cancel has the focus, OK runs `fn`. */
  function ask({ title, text, ok }, fn) {
    cTitle.textContent = title;
    cText.textContent = text;
    cOk.textContent = ok || TEXTS.delete_ok;
    pending = fn;
    confirm.showModal();
    cCancel.focus();
  }

  const ed = editor || createMemoryEditor({ notify, ask, now, offset, onChanged: () => load() });

  const limits = () => data.memory?.limits || normalizeMemory({}).limits;
  const scopeOf = (id) => (data.memory?.scopes || []).find((s) => s.notes.some((n) => n.id === String(id))) || null;
  const titleOf = (scope) => (data.memory?.scopes || []).find((s) => s.scope === scope)?.title || scopeView({ scope }).title;

  // ---- data ----
  async function load() {
    const mine = ++loadSeq;
    try {
      const answer = await api.getMemory();
      if (mine !== loadSeq) return;
      data.memory = normalizeMemory(answer);
      data.loaded = true;
      data.error = null;
    } catch (e) {
      if (mine !== loadSeq) return;
      if (e?.status !== 401) data.error = TEXTS.load_failed;
    }
    render();
  }

  // ---- rendering ----
  function render() {
    const m = data.memory;
    box.disabled = !data.loaded || switching;
    box.checked = !!m?.enabled;
    offHint.hidden = !data.loaded || m.enabled;
    forgetBtn.disabled = !data.loaded || totalNotes(m) === 0;
    panel.replaceChildren();
    if (data.error) {
      const p = el('p', 'page-error', data.error);
      p.setAttribute('role', 'alert');
      panel.append(p, button('Try again', 'btn', () => load()));
      return;
    }
    if (!data.loaded) { panel.appendChild(el('p', 'page-loading', 'Loading…')); return; }
    for (const s of m.scopes) panel.appendChild(section(s));
  }

  function section(s) {
    const lim = limits();
    const sec = el('section', `list-section memory-scope${s.kind === 'shared' ? ' shared' : ''}${s.gone ? ' gone' : ''}${s.inactive ? ' inactive' : ''}`);
    sec.dataset.scope = s.scope;
    const hid = `memory-scope-${++seqIds}`;
    sec.setAttribute('aria-labelledby', hid);
    const sh = el('div', 'section-head');
    const h = el('h3', null, s.title);
    h.id = hid;
    if (s.kindLabel) h.appendChild(el('span', 'memory-kind', s.kindLabel));
    if (s.gone && s.title !== TEXTS.gone) h.appendChild(el('span', 'memory-gone', TEXTS.gone));
    sh.append(h, el('span', 'section-count', countText(s.notes.length, lim.notes)));
    const sub = el('p', 'memory-sub', s.sub);
    sub.id = `${hid}-sub`;
    sec.append(sh, sub);

    if (!s.notes.length) sec.appendChild(el('p', 'memory-empty', TEXTS.empty));
    else {
      const ul = el('ul', 'rows');
      for (const n of s.notes) ul.appendChild(row(s, n));
      sec.appendChild(ul);
    }
    const full = s.notes.length >= lim.notes;
    const foot = el('div', 'memory-scope-actions');
    const add = button('Add a note', 'btn small memory-add', () => { setMessage(null); ed.openNew(s, lim); });
    add.disabled = full || s.gone || s.inactive;
    foot.appendChild(add);
    // a section nothing can be added to says why: its own line under the heading
    if ((s.gone || s.inactive) && !full) add.setAttribute('aria-describedby', sub.id);
    if (full) {
      const hint = el('p', 'memory-full', fullText(lim.notes));
      hint.id = `${hid}-full`;
      add.setAttribute('aria-describedby', hint.id);
      foot.appendChild(hint);
    }
    if (s.notes.length) {
      const all = button('Delete these notes', 'btn small ghost danger-text memory-forget-scope', () => askForgetScope(s));
      all.setAttribute('aria-label', `Delete these notes: ${s.title}`);
      foot.appendChild(all);
    }
    sec.appendChild(foot);
    return sec;
  }

  function row(s, n) {
    const li = el('li', 'row memory-row');
    li.dataset.id = n.id;
    const main = el('div', 'row-main');
    const open = button(n.title || 'Untitled note', 'row-name memory-open', () => openNote(n.id));
    main.appendChild(open);
    if (n.summary) main.appendChild(el('span', 'row-desc memory-summary', n.summary));
    const meta = el('span', 'row-meta');
    meta.appendChild(el('span', `memory-by by-${n.updated_by}`, byText(n.updated_by)));
    const when = formatWhen(n.updated_at, { now: now(), offset });
    if (when) meta.append(el('span', 'sep', '·'), el('span', 'memory-when', when));
    main.appendChild(meta);
    li.appendChild(main);
    const act = el('div', 'row-actions');
    const edit = button('Open', 'btn small ghost memory-edit', () => openNote(n.id));
    edit.setAttribute('aria-label', `Open ${n.title || 'note'}`);
    const del = button('Delete', 'btn small ghost danger-text memory-delete-btn', () => askDeleteNote(n));
    del.setAttribute('aria-label', `Delete ${n.title || 'note'}`);
    act.append(edit, del);
    li.appendChild(act);
    return li;
  }

  // ---- actions ----
  function openNote(id) {
    setMessage(null);
    const s = scopeOf(id);
    // deleted since the list was read: the editor closes and the page says so (no toast)
    ed.openNote(String(id), { scopeTitle: s ? s.title : '', limits: limits(), titleOf, onMissing: () => setMessage(TEXTS.note_gone) });
  }

  async function toggle(on) {
    switching = true;
    render();
    try {
      const r = await api.setMemoryEnabled(on);
      if (data.memory) data.memory.enabled = r && typeof r.enabled === 'boolean' ? r.enabled : on;
      notify(data.memory?.enabled ? TEXTS.on : TEXTS.off);
    } catch (e) {
      if (e?.status !== 401) notify(e?.detail || TEXTS.switch_failed, 'error');
    } finally {
      switching = false;
      render(); // a refused change shows the stored state again
    }
  }

  function askDeleteNote(n) {
    ask({ title: TEXTS.delete_note_title, text: deleteNoteText(n.title), ok: TEXTS.delete_ok }, async () => {
      try {
        await api.deleteMemoryNote(n.id);
        notify(TEXTS.deleted);
      } catch (e) {
        if (e?.status !== 401) notify(e?.detail || TEXTS.delete_failed, 'error');
      }
      await load();
    });
  }

  function askForgetScope(s) {
    ask({ title: TEXTS.delete_scope_title, text: `Every note of “${s.title}” is deleted. This cannot be undone.`, ok: TEXTS.delete_ok }, async () => {
      try {
        await api.forgetMemory(s.scope);
        notify(TEXTS.scope_forgotten);
      } catch (e) {
        if (e?.status !== 401) notify(e?.detail || TEXTS.forget_failed, 'error');
      }
      await load();
    });
  }

  function askForget() {
    ask({ title: TEXTS.forget_title, text: TEXTS.forget_text, ok: TEXTS.forget_ok }, async () => {
      try {
        await api.forgetMemory();
        notify(TEXTS.forgotten);
      } catch (e) {
        if (e?.status !== 401) notify(e?.detail || TEXTS.forget_failed, 'error');
      }
      await load();
    });
  }

  return {
    load,
    /** Show the page; with `noteId`, open that note once the list is read. */
    async show(noteId = null) {
      shown = true;
      page.hidden = false;
      setMessage(null);
      render();
      await load();
      if (!shown || noteId == null || noteId === '' || !data.loaded) return;
      // a note the list does not hold was deleted since its link was made: say so
      // without asking for it (a 404 would only add a failed request to the console)
      if (scopeOf(noteId)) openNote(noteId);
      else setMessage(TEXTS.note_gone);
    },
    hide() {
      shown = false;
      page.hidden = true;
      setMessage(null);
      // leaving the page closes what it opened
      if (ed.isOpen()) ed.close();
      if (confirm.open) { pending = null; confirm.close(); }
    },
    data: () => data,
  };
}
