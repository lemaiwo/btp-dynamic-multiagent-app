// Saved dashboards (the Dashboards page, the Save as dashboard dialog): the
// fixed texts, the status chip and error text of a refresh, the view model of
// a list row, the eight value formats of layout version 2 (through `Intl`, in
// a locale and time zone the caller passes), the agenda's grouping by local
// day, staleness, the PATCH body and the save dialog's checks. The checks
// mirror the server's field rules with the server's own texts, counted as the
// server counts (a title in UTF-16 units, a refresh request in code points).
// Pure: no DOM, no fetch.

import { resolve } from './paths.js';

export const LIMITS = { title: 120, description: 300, prompt: 4000, staleMin: 5, staleMax: 10080, dashboards: 50, agentRef: 80 };

/** The server's field rules (422), word for word. */
export const RULES = {
  title: 'title: must be 1 to 120 characters on one line',
  description: 'description: must be at most 300 characters on one line',
  prompt_length: 'refresh_prompt: must be 1 to 4,000 characters',
  prompt_control: 'refresh_prompt: control characters other than line feed and tab are not allowed',
  stale: 'stale_after_minutes: must be a whole number from 5 to 10,080',
  agent_ref: 'agent_ref: must be 1 to 80 characters',
};

/** Fixed texts; a value of the server or of the data never appears in them. */
export const TEXTS = {
  page_title: 'Dashboards',
  chip_never: 'Never refreshed',
  chip_ok: 'Up to date',
  chip_running: 'Refreshing…',
  chip_failed: 'Refresh failed',
  empty_list: 'Ask an agent for a dashboard in a chat, then use Save as dashboard in the viewer.',
  empty_list_title: 'No dashboards yet.',
  page_intro: 'Dashboards you saved from a chat. An agent refreshes their data when you ask, as you, with your access.',
  empty_widget: 'No items',
  no_data: 'No data yet. Refresh to load it.',
  not_refreshed: 'Not refreshed yet.',
  first_refresh: 'The first data is on its way.',
  refreshing_note: 'Refreshing… The data below is from the last refresh.',
  unsupported: 'This widget cannot be shown in this version.',
  cannot_show: 'This dashboard cannot be shown in this version.',
  agent_gone: 'Agent no longer exists',
  agent_unavailable: 'Agent no longer available',
  loading: 'Loading…',
  try_again: 'Try again',
  back_list: '← All dashboards',
  back_chat: '← Back to chat',
  more: 'More actions',
  refreshed_at: 'Refreshed',
  agent_unusable: 'This agent can no longer refresh this dashboard. Pick another agent in Edit.',
  refresh: 'Refresh',
  retry: 'Retry',
  edit: 'Edit',
  delete: 'Delete',
  open: 'Open',
  sign_in_link: 'Open Connectors',
  mode_manual: 'Only when I click Refresh',
  mode_on_open: 'When I open it, if older than the limit',
  // the save dialog
  save_button: 'Save as dashboard',
  save_title: 'Save as dashboard',
  save_hint: 'The agent runs the refresh request again whenever the dashboard is refreshed, as you, with your access.',
  save_prompt_note: 'Your last message was not filled in: it is short or refers to the earlier conversation, which a refresh does not see. Write in a full sentence what the agent should look up each time.',
  label_title: 'Title',
  label_description: 'Description',
  label_agent: 'Agent',
  label_prompt: 'Refresh request',
  label_mode: 'Refresh',
  label_stale: 'Refresh when older than (minutes)',
  pick_agent: 'Pick an agent.',
  pick_mode: 'Pick when the dashboard refreshes.',
  no_agents: 'None of your agents can refresh dashboards.',
  save: 'Save',
  cancel: 'Cancel',
  saved: 'Dashboard saved.',
  save_failed: 'The dashboard could not be saved.',
  // the page
  load_failed: 'The dashboards could not be loaded.',
  dashboard_failed: 'The dashboard could not be loaded.',
  not_found: 'No such dashboard',
  refresh_failed_start: 'The refresh could not be started.',
  changed: 'The dashboard was changed elsewhere. It has been reloaded.',
  delete_question: 'Delete this dashboard?',
  delete_text: 'The dashboard and its saved data are deleted. This cannot be undone.',
  deleted: 'Dashboard deleted.',
  delete_failed: 'The dashboard could not be deleted.',
  widget_up: 'Move up',
  widget_down: 'Move down',
  widget_hide: 'Hide',
  widget_show: 'Show',
  no_date: 'No date',
  // the save dialog and the edit dialog (Task 12)
  choose_agent: 'Choose an agent',
  admin_agents: 'Admin agents',
  my_agents: 'My agents',
  agents_failed: 'The agents could not be loaded.',
  not_available: '(no longer available)',
  edit_title: 'Edit dashboard',
  label_widgets: 'Widgets',
  widgets_hint: 'Change the order with Move up and Move down; a hidden widget is not shown on the page.',
  hidden_tag: 'Hidden',
  changes_saved: 'Changes saved.',
  close: 'Close',
  // the final fix round
  changed_elsewhere: 'This dashboard was changed elsewhere. The form now shows the current version; your changes were not saved.',
  reload_failed: 'This dashboard was changed elsewhere and could not be read again. Close this dialog and open it again.',
  session_expired: 'Your session has expired. Reload the page to sign in again.',
  refresh_done: 'Refresh finished. The dashboard shows the new data.',
};

/** The last refresh error (a fixed code of the server) in words. */
export const ERROR_TEXTS = {
  sign_in_needed: 'A service this dashboard uses needs you to sign in again.',
  agent_unavailable: 'The agent of this dashboard is no longer available to you. Pick another agent in Edit.',
  invalid_data: 'The agent did not return data in the expected form. Try again.',
  no_result: 'The agent answered without data. Try again.',
  timeout: 'The refresh took longer than 5 minutes and was stopped.',
  model_unavailable: 'The model is not available right now. Try again later.',
  run_failed: 'The refresh failed. Try again.',
  interrupted: 'The refresh was interrupted by a restart. Try again.',
  canceled: 'The refresh was stopped. Try again.',
};

/** The text shown for a missing value. */
export const EMPTY = '–';

const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const str = (v) => (typeof v === 'string' ? v : '');

/** The wording of an error code; an unknown code reads as a failed refresh (never the code); none is ''. */
export function errorText(code) {
  if (code == null || code === '') return '';
  return typeof code === 'string' && own(ERROR_TEXTS, code) ? ERROR_TEXTS[code] : ERROR_TEXTS.run_failed;
}

/** The status chip of a dashboard or summary: {text, tone: running|ok|error|none}. */
export function statusChip(d) {
  if (d?.refreshing === true) return { text: TEXTS.chip_running, tone: 'running' };
  if (d?.last_refresh_status === 'ok') return { text: TEXTS.chip_ok, tone: 'ok' };
  if (d?.last_refresh_status === 'failed') return { text: TEXTS.chip_failed, tone: 'error' };
  return { text: TEXTS.chip_never, tone: 'none' };
}

/** A list row of `GET /my/dashboards`. */
export function summaryView(s) {
  const agent = s?.agent && typeof s.agent === 'object' ? s.agent : {};
  return {
    id: String(s?.id ?? ''),
    title: str(s?.title),
    description: str(s?.description),
    agentRef: str(agent.ref),
    agentName: str(agent.name) || TEXTS.agent_gone,
    agentUsable: agent.usable === true,
    onOpen: s?.refresh_mode === 'on_open',
    refreshing: s?.refreshing === true,
    chip: statusChip(s),
    error: s?.last_refresh_status === 'failed' && s?.refreshing !== true ? errorText(s.last_refresh_error || 'run_failed') : '',
    signInNeeded: s?.last_refresh_status === 'failed' && s?.last_refresh_error === 'sign_in_needed',
    lastRefreshedAt: str(s?.last_refreshed_at),
    updatedAt: str(s?.updated_at),
  };
}

// ------------------------------------------------------------------ formats
const DATE_ONLY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const INSTANT_RE = /^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|z|[+-]\d{2}:?\d{2})?$/;

/** A date value: {date, dateOnly} or null. A date-only value is that calendar day (UTC midnight); an instant without an offset is read as UTC. */
export function parseWhen(value) {
  if (typeof value !== 'string') return null;
  const d = DATE_ONLY_RE.exec(value);
  if (d) {
    const at = new Date(Date.UTC(Number(d[1]), Number(d[2]) - 1, Number(d[3])));
    return at.getUTCFullYear() === Number(d[1]) && at.getUTCMonth() === Number(d[2]) - 1 && at.getUTCDate() === Number(d[3])
      ? { date: at, dateOnly: true } : null;
  }
  const m = INSTANT_RE.exec(value);
  if (!m) return null;
  // rebuilt in the one form every browser parses: seconds, milliseconds, Z or ±HH:MM
  const zone = !m[5] || m[5] === 'z' ? 'Z' : m[5].length === 5 ? `${m[5].slice(0, 3)}:${m[5].slice(3)}` : m[5];
  const ms = (m[4] || '').padEnd(3, '0').slice(0, 3);
  const at = new Date(`${m[1]}T${m[2]}:${m[3] || '00'}.${ms}${zone}`);
  return Number.isNaN(at.getTime()) ? null : { date: at, dateOnly: false };
}

function safeFormat(make, locale, options, value) {
  try { return make(locale, options).format(value); } catch { /* a bad locale or time zone */ }
  try { return make(undefined, { ...options, timeZone: options.timeZone ? 'UTC' : undefined }).format(value); } catch { return String(value); }
}
const num = (v, locale, options) => safeFormat((l, o) => new Intl.NumberFormat(l, o), locale, options, v);
const when = (v, locale, options) => safeFormat((l, o) => new Intl.DateTimeFormat(l, o), locale, options, v);

/**
 * A KPI number in the locale: up to two decimals below 10,000, the compact
 * form above (12.3K in en-US, 12.300 in de-DE as Intl writes it).
 */
export function kpiNumber(v, locale) {
  if (typeof v !== 'number' || !Number.isFinite(v)) return EMPTY;
  return Math.abs(v) < 1e4 ? num(v, locale, { maximumFractionDigits: 2 })
    : num(v, locale, { notation: 'compact', maximumFractionDigits: 1 });
}

function scalarText(v) {
  if (v == null) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return null;
}

/**
 * A value of the data in one of the eight formats (number, percent, currency,
 * hours, date, datetime, time, text) for `locale` and `timeZone` (undefined:
 * the browser's). A missing value is EMPTY; a value of the wrong kind (a text
 * in a number column, an unreadable date) is shown as it is, never coerced;
 * an object is EMPTY, a list of values is joined with ", ".
 */
export function formatValue(value, format, locale, timeZone) {
  if (value === null || value === undefined) return EMPTY;
  if (Array.isArray(value)) {
    const parts = value.map(scalarText);
    return parts.length && parts.every((p) => p !== null) ? parts.filter((p) => p !== '').join(', ') || EMPTY : EMPTY;
  }
  if (typeof value === 'object') return EMPTY;
  const isNum = typeof value === 'number' && Number.isFinite(value);
  switch (format) {
    case 'number': return isNum ? num(value, locale, { maximumFractionDigits: 2 }) : String(value);
    case 'percent': return isNum ? num(value / 100, locale, { style: 'percent', maximumFractionDigits: 2 }) : String(value);
    case 'currency': return isNum ? num(value, locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : String(value);
    case 'hours': return isNum ? `${num(value, locale, { maximumFractionDigits: 2 })} h` : String(value);
    case 'date':
    case 'datetime':
    case 'time': {
      const w = parseWhen(value);
      if (!w) return String(value);
      if (w.dateOnly) return format === 'time' ? String(value) : when(w.date, locale, { dateStyle: 'medium', timeZone: 'UTC' });
      const tz = timeZone || undefined;
      if (format === 'date') return when(w.date, locale, { dateStyle: 'medium', timeZone: tz });
      if (format === 'time') return when(w.date, locale, { timeStyle: 'short', timeZone: tz });
      return when(w.date, locale, { dateStyle: 'medium', timeStyle: 'short', timeZone: tz });
    }
    default: return String(value);
  }
}

// ------------------------------------------------------------------ agenda
/** "YYYY-MM-DD" of an instant in a time zone (the browser's when none or a bad one). */
export function dayKey(date, timeZone) {
  const options = { year: 'numeric', month: '2-digit', day: '2-digit', timeZone: timeZone || undefined };
  let parts;
  try { parts = new Intl.DateTimeFormat('en-CA', options).formatToParts(date); } catch {
    parts = new Intl.DateTimeFormat('en-CA', { ...options, timeZone: undefined }).formatToParts(date);
  }
  const get = (t) => parts.find((p) => p.type === t)?.value || '';
  return `${get('year')}-${get('month')}-${get('day')}`;
}

const valueAt = (item, path) => (typeof path === 'string' && path ? resolve(item, path)[1] : null);

/**
 * The items of an agenda grouped by the local day of their start:
 * [{day: 'YYYY-MM-DD' | null, items: [{item, index, start, end, allDay,
 * title, tag, detail}]}], days ascending, then one group with day null for
 * the items without a readable start. Inside a day, all-day items (a
 * date-only start) come first, then by start time; equal starts keep their
 * order. A non-object item is left out.
 */
export function groupAgendaByDay(items, fields, timeZone) {
  if (!Array.isArray(items)) return [];
  const f = fields && typeof fields === 'object' ? fields : {};
  const days = new Map();
  const undated = [];
  items.forEach((item, index) => {
    if (item === null || typeof item !== 'object' || Array.isArray(item)) return;
    const start = parseWhen(valueAt(item, f.start));
    const end = parseWhen(valueAt(item, f.end));
    const entry = {
      item, index,
      start: start ? start.date : null,
      end: end ? end.date : null,
      allDay: start ? start.dateOnly : false,
      title: valueAt(item, f.title),
      tag: valueAt(item, f.tag),
      detail: valueAt(item, f.detail),
    };
    if (!start) { undated.push(entry); return; }
    const key = start.dateOnly ? start.date.toISOString().slice(0, 10) : dayKey(start.date, timeZone);
    if (!days.has(key)) days.set(key, []);
    days.get(key).push(entry);
  });
  const order = (a, b) => (a.allDay !== b.allDay ? (a.allDay ? -1 : 1) : a.start.getTime() - b.start.getTime() || a.index - b.index);
  const out = [...days.keys()].sort().map((day) => ({ day, items: days.get(day).sort(order) }));
  if (undated.length) out.push({ day: null, items: undated });
  return out;
}

// ------------------------------------------------------------------ staleness
const minutesOk = (n) => Number.isInteger(n) && n >= LIMITS.staleMin && n <= LIMITS.staleMax;

/**
 * As the server reads it: refresh mode on_open and no snapshot, or the newest
 * older than stale_after_minutes at `now`. A stamp or limit that cannot be
 * read falls back to the server's `stale` flag.
 */
export function isStale(d, now = new Date()) {
  if (d?.refresh_mode !== 'on_open') return false;
  if (!d.snapshot) return true;
  const at = Date.parse(str(d.snapshot.created_at));
  if (Number.isNaN(at) || !minutesOk(d.stale_after_minutes)) return d.stale === true;
  return now.getTime() - at > d.stale_after_minutes * 60_000;
}

/**
 * Post /refresh on open (once per page view, the caller keeps that): stale,
 * not refreshing, an agent that can refresh it, and the last refresh did not
 * fail (a failed one is retried by hand: the strip has Retry), so a broken
 * dashboard does not run the model again on every page view.
 */
export function shouldRefreshOnOpen(d, now = new Date()) {
  return d?.refreshing !== true && d?.agent?.usable === true && d?.last_refresh_status !== 'failed' && isStale(d, now);
}

// ------------------------------------------------------------------ PATCH
function storedWidgets(d) {
  const ws = Array.isArray(d?.layout?.widgets) ? d.layout.widgets : [];
  return ws.filter((w) => w && typeof w.id === 'string').map((w) => ({ id: w.id, hidden: w.hidden === true }));
}

/**
 * The PATCH body of an edit: `expected_updated_at` (the stamp of the version
 * shown) and only the fields that differ from `dashboard`, as typed (the
 * server cleans and checks them); an empty description is null. `widgets`
 * ([{id, hidden}] in the new order) becomes a full permutation of the stored
 * widgets: the listed ones in that order (an unknown id or a repeat dropped,
 * a non-boolean `hidden` keeps the stored state), then the others in stored
 * order; it is sent only when order or state changed. Throws when the
 * dashboard has no `updated_at` (never a body without the stamp).
 */
export function patchBody(dashboard, edits = {}) {
  // a body without the stamp would be refused (422) or, worse, read as a blind write: never sent
  if (typeof dashboard?.updated_at !== 'string' || !dashboard.updated_at) throw new Error('patchBody: the dashboard has no updated_at');
  const body = { expected_updated_at: dashboard.updated_at };
  const e = edits && typeof edits === 'object' ? edits : {};
  for (const key of ['title', 'refresh_prompt', 'refresh_mode', 'stale_after_minutes']) {
    if (own(e, key) && e[key] !== dashboard?.[key]) body[key] = e[key];
  }
  if (own(e, 'description')) {
    const next = e.description === '' || e.description == null ? null : e.description;
    if (next !== (dashboard?.description || null)) body.description = next;
  }
  if (own(e, 'agent_ref') && e.agent_ref !== dashboard?.agent?.ref) body.agent_ref = e.agent_ref;
  if (Array.isArray(e.widgets)) {
    const stored = storedWidgets(dashboard);
    const byId = new Map(stored.map((w) => [w.id, w]));
    const seen = new Set();
    const next = [];
    for (const w of e.widgets) {
      if (!w || typeof w.id !== 'string' || !byId.has(w.id) || seen.has(w.id)) continue;
      seen.add(w.id);
      next.push({ id: w.id, hidden: typeof w.hidden === 'boolean' ? w.hidden : byId.get(w.id).hidden });
    }
    for (const w of stored) if (!seen.has(w.id)) next.push({ ...w });
    const same = next.length === stored.length && next.every((w, i) => w.id === stored[i].id && w.hidden === stored[i].hidden);
    if (!same) body.widgets = next;
  }
  return body;
}

// ------------------------------------------------------------------ the save dialog
// agents.webchat.store.one_line: control and separator characters become a
// space, format, surrogate, private-use and unassigned characters are dropped,
// whitespace collapsed.
const TO_SPACE_RE = /[\p{Cc}\p{Zl}\p{Zp}]/gu;
const DROP_RE = /[\p{Cf}\p{Cs}\p{Co}\p{Cn}]/gu;
export function oneLine(text) {
  return String(text ?? '').replace(DROP_RE, '').replace(TO_SPACE_RE, ' ').split(/\s+/).filter(Boolean).join(' ');
}

// C0/C1 controls (CR included once it is a line feed) and lone surrogates; tab and line feed are text
const CONTROL_RE = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;
const lineFeeds = (text) => String(text).replace(/\r\n?/g, '\n');

/**
 * Check a save or edit form -> {field: text}; empty when it may be sent.
 * form = {title, description?, agent_ref, refresh_prompt, refresh_mode?,
 * stale_after_minutes?}. The texts are the server's, except the dialog's own
 * for a missing agent or refresh mode.
 */
export function validateSaveForm(form) {
  const errors = {};
  const title = oneLine(form?.title);
  if (!title || title.length > LIMITS.title) errors.title = RULES.title;
  if (form?.description != null && oneLine(form.description).length > LIMITS.description) errors.description = RULES.description;
  if (typeof form?.agent_ref !== 'string' || !form.agent_ref) errors.agent_ref = TEXTS.pick_agent;
  else if (form.agent_ref.length > LIMITS.agentRef) errors.agent_ref = RULES.agent_ref; // in UTF-16 units: the stricter count (the column is String(80))
  const prompt = lineFeeds(typeof form?.refresh_prompt === 'string' ? form.refresh_prompt : '');
  // the server's order: the length first, then the control characters
  if (!prompt.trim() || [...prompt].length > LIMITS.prompt) errors.refresh_prompt = RULES.prompt_length;
  else if (CONTROL_RE.test(prompt)) errors.refresh_prompt = RULES.prompt_control;
  if (form?.refresh_mode !== undefined && form.refresh_mode !== 'manual' && form.refresh_mode !== 'on_open') errors.refresh_mode = TEXTS.pick_mode;
  if (form && own(form, 'stale_after_minutes') && form.stale_after_minutes !== undefined && !minutesOk(form.stale_after_minutes)) errors.stale_after_minutes = RULES.stale;
  return errors;
}

const FORM_FIELDS = ['title', 'description', 'agent_ref', 'refresh_prompt', 'refresh_mode', 'stale_after_minutes'];

/** The form field a server refusal names (its text starts with "<field>:"), or null. */
export function refusedField(detail) {
  if (typeof detail !== 'string') return null;
  const m = /^([a-z_]+):/.exec(detail);
  return m && FORM_FIELDS.includes(m[1]) ? m[1] : null;
}

/** The POST /from-file body of a checked form: the prompt with line feeds, nothing else added. */
export function saveBody(fileId, form) {
  const body = { file_id: fileId, title: form.title, agent_ref: form.agent_ref, refresh_prompt: lineFeeds(form.refresh_prompt) };
  if (form.refresh_mode !== undefined) body.refresh_mode = form.refresh_mode;
  if (form.stale_after_minutes !== undefined) body.stale_after_minutes = form.stale_after_minutes;
  return body;
}

const carries = (m, fileId) => (Array.isArray(m?.parts) && m.parts.some((p) => p?.type === 'file' && String(p.file_id ?? p.id ?? '') === fileId))
  || (Array.isArray(m?.files) && m.files.some((f) => String(f?.id ?? f?.file_id ?? '') === fileId));

/**
 * The refresh request a save dialog starts from: the text of the user
 * message right before the assistant message that carries the file, trimmed
 * and cut at 4,000 code points; '' when there is none.
 */
export function refreshPromptFrom(messages, fileId) {
  if (!Array.isArray(messages) || fileId == null) return '';
  const id = String(fileId);
  const at = messages.findIndex((m) => m?.role === 'assistant' && carries(m, id));
  if (at < 0) return '';
  for (let i = at - 1; i >= 0; i -= 1) {
    if (messages[i]?.role === 'user') return [...str(messages[i].content).trim()].slice(0, LIMITS.prompt).join('');
  }
  return '';
}

const BACK_WORD = /\b(it|them|above)\b/i;
const BACK_END = /\b(this|that|these|those)\b\s*([.,!?;:]|$)/i;

/**
 * Does a chat message only make sense inside its conversation? True for a
 * blank one, one of fewer than 5 words, and one that points back ("it",
 * "them", "above", or "this" / "that" / "these" / "those" with no noun after
 * it). A refresh runs without the conversation, so such a message is not a
 * usable refresh request. A guess that errs towards asking the user to write.
 */
export function refersBack(text) {
  const t = str(text).trim();
  if (!t) return true;
  if (t.split(/\s+/).length < 5) return true;
  return BACK_WORD.test(t) || BACK_END.test(t);
}
