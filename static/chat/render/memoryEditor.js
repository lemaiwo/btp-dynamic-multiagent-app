// The editor of one memory note: a <dialog> like the routine editor's. Title
// and content with counters as the server counts (the title in UTF-16 units,
// the content in code points: no maxLength on the content), checked by memory.js with fixed texts before anything
// is sent. An existing note is read first (GET .../notes/{id}) and shows who
// wrote it last; Save PUTs it, Delete asks first (through the page's confirm).
// A new note is POSTed with its scope. A refusal of the server (404, 409, 422)
// shows the server's own text in the editor's error line. Everything of the
// server and of the model goes in as text or as a field's value.

import * as api from '../api.js';
import { field } from './agentEditor.js';
import { formatWhen, localOffset } from '../routines.js';
import { LIMITS, TEXTS, validateNote, newNoteBody, noteBody, byText, codePoints, utf16Units, deleteNoteText } from '../memory.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

function counter(control, limit, count = codePoints) {
  const c = el('p', 'counter');
  c.setAttribute('aria-live', 'polite');
  const update = () => {
    const n = count(control.value);
    c.textContent = `${n.toLocaleString('en-US')} / ${limit.toLocaleString('en-US')}`;
    c.classList.toggle('over', n > limit);
  };
  control.addEventListener('input', update);
  update();
  return { el: c, update };
}

/**
 * createMemoryEditor({notify, ask, onChanged, now, offset}) -> {openNew, openNote, close, isOpen}
 *   openNew(scopeView, limits)            a new note in that scope
 *   openNote(id, {scopeTitle, limits, titleOf})  an existing note, read from the server
 * `ask({title, text, ok}, fn)` is the page's confirm; `onChanged({deleted, created})` after a 2xx write.
 */
export function createMemoryEditor({ notify, ask, onChanged, now = () => new Date(), offset = localOffset }) {
  const dialog = document.createElement('dialog');
  dialog.className = 'panel memory-editor';
  dialog.setAttribute('aria-labelledby', 'memory-editor-title');
  document.body.appendChild(dialog);
  let busy = false;
  let seq = 0;
  dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener('close', () => { seq++; dialog.replaceChildren(); });

  function build({ heading, scopeTitle, limits, note = null }) {
    dialog.replaceChildren();
    const form = el('form', 'panel-form');
    form.noValidate = true;
    const head = el('header', 'panel-head');
    const h = el('h2', null, heading);
    h.id = 'memory-editor-title';
    const closeBtn = el('button', 'icon-btn panel-close', '×');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close');
    closeBtn.addEventListener('click', () => { if (!busy) dialog.close(); });
    head.append(h, closeBtn);
    const body = el('div', 'panel-body');
    const where = el('p', 'memory-where');
    const whereName = el('strong', 'memory-scope-name', scopeTitle);
    where.append(el('span', 'memory-where-label', 'In: '), whereName);
    const meta = el('p', 'memory-meta');
    meta.hidden = true;

    const title = document.createElement('input');
    title.type = 'text';
    title.className = 'memory-title-input';
    title.autocomplete = 'off';
    const tCount = counter(title, limits.title, utf16Units);
    const fTitle = field('Title', title, { hint: tCount.el });
    fTitle.wrap.classList.add('memory-title-field');

    const content = document.createElement('textarea');
    content.className = 'memory-content';
    content.rows = 10;
    content.placeholder = 'What the agents should remember, for example a preference or the system you work on.';
    const cCount = counter(content, limits.content);
    const fContent = field('Note', content, { hint: cCount.el });
    fContent.wrap.classList.add('memory-content-field');

    const grid = el('div', 'panel-grid');
    grid.append(fTitle.wrap, fContent.wrap);
    body.append(where, meta, grid);

    const foot = el('footer', 'panel-foot');
    const formError = el('p', 'form-error');
    formError.setAttribute('role', 'alert');
    formError.hidden = true;
    const del = el('button', 'btn ghost danger-text memory-delete', 'Delete');
    del.type = 'button';
    del.hidden = !note;
    const cancel = el('button', 'btn', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', () => { if (!busy) dialog.close(); });
    const save = el('button', 'btn primary memory-save', note ? 'Save' : 'Add note');
    save.type = 'submit';
    foot.append(del, formError, cancel, save);
    form.append(head, body, foot);
    dialog.appendChild(form);

    const showError = (text) => { formError.textContent = text || ''; formError.hidden = !text; };
    const fill = (n) => {
      title.value = n.title || '';
      content.value = n.content || '';
      tCount.update();
      cCount.update();
      const when = formatWhen(n.updated_at, { now: now(), offset });
      meta.textContent = [byText(n.updated_by), when].filter(Boolean).join(' · ');
      meta.hidden = false;
    };
    const setLoading = (on) => {
      title.disabled = on;
      content.disabled = on;
      save.disabled = on;
      del.disabled = on;
    };
    return { form, title, content, fTitle, fContent, save, del, showError, fill, setLoading, whereName };
  }

  function wire(ui, { limits, submit, noteId = null }) {
    ui.form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy) return;
      ui.showError('');
      const values = { title: ui.title.value, content: ui.content.value };
      const errs = validateNote(values, limits);
      ui.fTitle.setError(errs.title || '');
      ui.fContent.setError(errs.content || '');
      if (errs.title) { ui.title.focus(); return; }
      if (errs.content) { ui.content.focus(); return; }
      busy = true;
      ui.save.disabled = true;
      try {
        await submit(values);
      } catch (err) {
        if (err?.status !== 401) ui.showError(err?.detail || TEXTS.save_failed);
      } finally {
        busy = false;
        if (dialog.open) ui.save.disabled = false;
      }
    });
    ui.del.addEventListener('click', () => {
      if (busy || noteId == null) return;
      ask({ title: TEXTS.delete_note_title, text: deleteNoteText(ui.title.value), ok: TEXTS.delete_ok }, async () => {
        busy = true;
        try {
          await api.deleteMemoryNote(noteId);
          dialog.close();
          notify(TEXTS.deleted);
          onChanged?.({ deleted: true });
        } catch (err) {
          if (err?.status !== 401) ui.showError(err?.detail || TEXTS.delete_failed);
        } finally {
          busy = false;
        }
      });
    });
  }

  function openNew(scope, limits = LIMITS) {
    const ui = build({ heading: 'New note', scopeTitle: scope.title, limits });
    wire(ui, {
      limits,
      submit: async (values) => {
        await api.createMemoryNote(newNoteBody(scope.scope, values));
        dialog.close();
        notify(TEXTS.created);
        onChanged?.({ created: true });
      },
    });
    dialog.showModal();
    ui.title.focus();
  }

  /** `onMissing()`, when given, is called for a 404 instead of the "No such note" toast. */
  async function openNote(id, { scopeTitle = '', limits = LIMITS, titleOf = null, onMissing = null } = {}) {
    const mine = ++seq;
    const ui = build({ heading: 'Edit note', scopeTitle: scopeTitle || '…', limits, note: { id } });
    wire(ui, {
      limits,
      noteId: id,
      submit: async (values) => {
        await api.updateMemoryNote(id, noteBody(values));
        dialog.close();
        notify(TEXTS.saved);
        onChanged?.({});
      },
    });
    ui.setLoading(true);
    if (!dialog.open) dialog.showModal();
    try {
      const n = await api.getMemoryNote(id);
      if (mine !== seq || !dialog.open) return;
      ui.fill(n && typeof n === 'object' ? n : {});
      // a note opened from a link before the list knew it: its scope's title from the answer
      if (!scopeTitle && typeof n?.scope === 'string' && titleOf) ui.whereName.textContent = titleOf(n.scope);
      ui.setLoading(false);
      ui.title.focus();
    } catch (err) {
      if (mine !== seq) return;
      dialog.close();
      if (err?.status === 404 && onMissing) onMissing();
      else if (err?.status !== 401) notify(err?.detail || (err?.status === 404 ? TEXTS.no_note : TEXTS.note_failed), 'error');
      if (err?.status === 404) onChanged?.({});
    }
  }

  return { openNew, openNote, close: () => dialog.open && dialog.close(), isOpen: () => dialog.open };
}
