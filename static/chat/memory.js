// Agent memory (the Memory page and the saved-to-memory line): the reading of
// GET /chat/api/my/memory, the wording of a scope and of a note, the pre-save
// checks of a note with fixed texts (lengths as the server counts them: the
// title in UTF-16 units, the content in code points), the request bodies and the hash of the page (#/memory, or
// #/memory?note=<id> to open one note). Pure: no DOM, no fetch.

export const LIMITS = { notes: 50, title: 80, content: 4000 };

const fmt = (n) => Number(n).toLocaleString('en-US');

/** Fixed texts; a value of the server never appears in them. */
export const TEXTS = {
  intro: 'What the agents remember about you between conversations. They save notes here as they learn your preferences and context; every save shows in the chat. You can read, change and delete every note.',
  switch_label: 'Remember things between conversations',
  off_hint: 'Memory is off: agents neither read nor save notes. Your notes stay here until you delete them.',
  about_me: 'About me',
  about_me_sub: 'Every agent reads these notes.',
  agent_sub: 'Only this agent reads these notes.',
  gone: 'Agent no longer exists',
  gone_sub: 'No agent reads these notes any more.',
  inactive_sub: 'This agent does not use memory for you at the moment. You can still read, edit and delete these notes.',
  by_agent: 'Saved by the agent',
  by_user: 'Edited by you',
  empty: 'No notes yet.',
  title: 'Write a title on one line.',
  content: 'Write the note.',
  control: 'Remove the control characters (line breaks and tabs are fine).',
  title_control: 'The title must be one line without control characters.',
  load_failed: 'Your memory could not be loaded.',
  note_failed: 'The note could not be loaded.',
  save_failed: 'The note could not be saved.',
  delete_failed: 'The note could not be deleted.',
  forget_failed: 'The notes could not be deleted.',
  switch_failed: 'The setting could not be changed.',
  no_note: 'No such note',
  note_gone: 'This note no longer exists.',
  saved: 'Note saved.',
  created: 'Note added.',
  deleted: 'Note deleted.',
  forgotten: 'Every note is deleted.',
  scope_forgotten: 'The notes are deleted.',
  on: 'Memory is on.',
  off: 'Memory is off.',
  forget_title: 'Forget everything?',
  forget_text: 'Every note in every memory is deleted: About me and the notes of each agent. This cannot be undone.',
  forget_ok: 'Forget everything',
  delete_note_title: 'Delete this note?',
  delete_scope_title: 'Delete these notes?',
  delete_ok: 'Delete',
};

/** "50 notes" texts that carry the limit (a number of the contract, never a user value). */
export function fullText(limit) { return `This memory is full (${fmt(limit)} notes). Delete a note to add another.`; }
export function titleLengthText(limit) { return `Write a title of 1 to ${fmt(limit)} characters.`; }
export function contentLengthText(limit) { return `Write 1 to ${fmt(limit)} characters.`; }
export function countText(n, limit) { return `${fmt(n)} of ${fmt(limit)}`; }
/** The question before one note is deleted: it claims no more than that the note goes and agents no longer get it. */
export function deleteNoteText(title) { return `“${title}” is deleted. Agents no longer get it.`; }

export const KIND_LABELS = { orchestrator: 'Orchestrator', admin: 'Admin agent', mine: 'Personal agent' };

const posInt = (v, d) => (Number.isInteger(v) && v > 0 ? v : d);
const str = (v) => (typeof v === 'string' ? v : '');

/** The limits of an answer, with the contract's numbers as defaults. */
export function limitsOf(answer) {
  const l = answer && typeof answer === 'object' && answer.limits && typeof answer.limits === 'object' ? answer.limits : {};
  return { notes: posInt(l.notes, LIMITS.notes), title: posInt(l.title, LIMITS.title), content: posInt(l.content, LIMITS.content) };
}

function noteOf(n) {
  return {
    id: String(n.id),
    title: str(n.title),
    summary: str(n.summary),
    updated_at: str(n.updated_at),
    updated_by: n.updated_by === 'user' ? 'user' : 'agent',
  };
}

/**
 * One scope as the page shows it: {scope, kind, title, kindLabel, sub, gone, inactive, notes}.
 * The shared scope is "About me"; a scope whose agent is gone keeps its name
 * (when there is one) and is marked "Agent no longer exists". A scope with
 * `active: false` (its agent does not use memory for this user now) is
 * `inactive`: its notes stay readable, nothing is added there; a scope
 * without the key counts as active.
 */
export function scopeView(s) {
  const scope = str(s?.scope);
  const kind = s?.kind === 'shared' || scope === 'shared' ? 'shared' : (KIND_LABELS[s?.kind] ? s.kind : '');
  const gone = kind !== 'shared' && s?.exists === false;
  const inactive = kind !== 'shared' && !gone && s?.active === false;
  const name = str(s?.name).trim();
  const notes = (Array.isArray(s?.notes) ? s.notes : []).filter((n) => n && typeof n === 'object' && n.id != null).map(noteOf);
  if (kind === 'shared') return { scope, kind, title: TEXTS.about_me, kindLabel: '', sub: TEXTS.about_me_sub, gone: false, inactive: false, notes };
  const title = name || (kind === 'orchestrator' ? KIND_LABELS.orchestrator : TEXTS.gone);
  return {
    scope,
    kind,
    title,
    // no tag that repeats the title ("Orchestrator Orchestrator")
    kindLabel: KIND_LABELS[kind] && KIND_LABELS[kind] !== title ? KIND_LABELS[kind] : '',
    sub: gone ? TEXTS.gone_sub : (inactive ? TEXTS.inactive_sub : TEXTS.agent_sub),
    gone,
    inactive,
    notes,
  };
}

/** GET /my/memory -> {enabled, limits, scopes}; the shared scope first, always there. */
export function normalizeMemory(answer) {
  const a = answer && typeof answer === 'object' ? answer : {};
  const views = (Array.isArray(a.scopes) ? a.scopes : []).filter((s) => s && typeof s === 'object' && typeof s.scope === 'string' && s.scope).map(scopeView);
  const seen = new Set();
  const unique = views.filter((v) => (seen.has(v.scope) ? false : seen.add(v.scope)));
  const shared = unique.find((v) => v.kind === 'shared') || scopeView({ scope: 'shared', kind: 'shared', notes: [] });
  return { enabled: a.enabled !== false, limits: limitsOf(a), scopes: [shared, ...unique.filter((v) => v !== shared)] };
}

export function totalNotes(memory) {
  return (memory?.scopes || []).reduce((n, s) => n + s.notes.length, 0);
}

/** "Saved by the agent" / "Edited by you". */
export function byText(updatedBy) { return updatedBy === 'user' ? TEXTS.by_user : TEXTS.by_agent; }

// C0/C1 controls (CR included) and lone surrogates; tab and line feed are text in the content
const CONTROL_RE = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;
// the title is one line: no control character at all
const TITLE_CONTROL_RE = /[\u0000-\u001F\u007F-\u009F\u2028\u2029]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/** Length in code points, as the server counts the content (an emoji is one, not two UTF-16 units). */
export function codePoints(text) { return [...String(text ?? '')].length; }
/** Length in UTF-16 units, as the server counts the title (its NVARCHAR column: an emoji is two). */
export function utf16Units(text) { return String(text ?? '').length; }

/** Check a note form {title, content} -> {field: text}; empty when it may be sent. */
export function validateNote(form, limits = LIMITS) {
  const errors = {};
  const title = typeof form?.title === 'string' ? form.title : '';
  const content = typeof form?.content === 'string' ? form.content : '';
  if (!title.trim()) errors.title = TEXTS.title;
  else if (TITLE_CONTROL_RE.test(title)) errors.title = TEXTS.title_control;
  else if (utf16Units(title) > limits.title) errors.title = titleLengthText(limits.title);
  if (!content.trim()) errors.content = TEXTS.content;
  else if (CONTROL_RE.test(content)) errors.content = TEXTS.control;
  else if (codePoints(content) > limits.content) errors.content = contentLengthText(limits.content);
  return errors;
}

/** POST body of a new note: exactly {scope, title, content}, as typed. */
export function newNoteBody(scope, form) { return { scope, title: form.title, content: form.content }; }
/** PUT body of a note: exactly {title, content}, as typed. */
export function noteBody(form) { return { title: form.title, content: form.content }; }

/** The `?scope=` of DELETE /my/memory for one scope. */
export function scopeQuery(scope) { return `?scope=${encodeURIComponent(scope)}`; }

/** The hash of the Memory page, opened on one note when `noteId` is given. */
export function memoryHash(noteId = null) {
  return noteId == null || noteId === '' ? '#/memory' : `#/memory?note=${encodeURIComponent(String(noteId))}`;
}

/** null when `hash` is not the Memory page, else {note: id | null}. */
export function parseMemoryHash(hash) {
  const m = /^#\/memory(?:\?([^#]*))?$/.exec(String(hash || ''));
  if (!m) return null;
  let note = null;
  for (const pair of (m[1] || '').split('&')) {
    const [k, v = ''] = pair.split('=');
    if (k === 'note' && v) { try { note = decodeURIComponent(v); } catch { note = null; } }
  }
  return { note };
}

export const LINE_LEADS = {
  saved: 'Saved to memory: ',
  // a save to "About me" reaches every agent of the user: it is worded apart
  saved_shared: 'Saved to memory (About me, used by all your agents): ',
  deleted: 'Removed from memory: ',
};

/** The words of a `memory` part: {lead, title, link} (link only for a save with a note id). */
export function memoryLine(part) {
  const saved = part?.action === 'saved';
  return {
    lead: saved ? (part?.scope === 'shared' ? LINE_LEADS.saved_shared : LINE_LEADS.saved) : LINE_LEADS.deleted,
    title: str(part?.title) || 'a note',
    link: saved && part?.note_id != null && part.note_id !== '' ? memoryHash(part.note_id) : null,
  };
}
