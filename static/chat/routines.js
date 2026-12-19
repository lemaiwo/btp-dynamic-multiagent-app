// Routines (a prompt the user scheduled, daily or weekly): the conversion
// between the page's local weekday and time of day and the API's UTC
// schedule `{kind, time, weekday}`, the wording of a schedule, of a run time
// and of the last run, the pre-save checks that mirror the server's rules
// with fixed texts, and the request body. The offset of the local zone comes
// from an injectable function `(date) => minutes east of UTC`, so the tests
// are deterministic; the page passes `localOffset`. The offset at the time
// of saving is used, so a routine shifts by an hour when daylight saving
// changes (a decision of the design). Pure: no DOM, no fetch.

import { NAME_RE, TEXTS as AGENT_TEXTS, isAdvanced, pickerGroups } from './myagents.js';

export const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const SHORT_DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const DAY = 24 * 60;

export const LIMITS = { name: 64, prompt: 4000, failures: 5, routines: 5 };

/** Fixed texts; a value never appears in them. */
export const TEXTS = {
  hint: 'Runs without you: tools that need your sign-in are not available, and it runs with basic access.',
  name: AGENT_TEXTS.name,
  name_taken: 'You already have a routine of this name.',
  prompt: 'Write 1 to 4,000 characters.',
  control: AGENT_TEXTS.control,
  kind: 'Pick daily or weekly.',
  weekday: 'Pick a day of the week.',
  time: 'Pick a time of day.',
  limit: 'You have 5 routines, the most you can have. Delete one to add another.',
  disabled_failures: 'Switched off after 5 failed runs in a row. Switch it on to try again.',
  disabled_agent: 'Switched off: its agent is no longer available.',
  disabled: 'Switched off.',
  unknown_schedule: 'Unknown schedule',
  save_failed: 'The routine could not be saved.',
};

/** The last error of a run (a fixed code of the server) in words. */
export const ERROR_TEXTS = {
  agent_unavailable: 'Its agent is no longer available to routines.',
  timeout: 'The run took longer than 10 minutes and was stopped.',
  interrupted: 'The app restarted while the routine ran.',
  run_failed: 'The run failed.',
  model_unavailable: 'The model is not available.',
  credential_required: 'A tool needed your sign-in, which a routine does not have.',
};

/** The browser's offset at `at`: minutes east of UTC. */
export function localOffset(at = new Date()) { return -at.getTimezoneOffset(); }

function offsetAt(offset, at) {
  const n = Number(typeof offset === 'function' ? offset(at) : offset);
  return Number.isFinite(n) ? Math.trunc(n) : 0;
}

const TIME_RE = /^([01][0-9]|2[0-3]):([0-5][0-9])$/;

/** Minutes of the day of an exact "HH:MM" (ASCII digits), else null. */
export function parseTime(text) {
  const m = TIME_RE.exec(typeof text === 'string' ? text : '');
  return m ? Number(m[1]) * 60 + Number(m[2]) : null;
}

/** "HH:MM" of minutes of the day. */
export function timeText(minutes) {
  const m = ((Math.trunc(minutes) % DAY) + DAY) % DAY;
  return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
}

function isWeekday(v) { return Number.isInteger(v) && v >= 0 && v <= 6; }

/** Move a weekday + minute of day by `delta` minutes: {weekday, minutes}. */
function shift(weekday, minutes, delta) {
  const total = minutes + delta;
  const days = Math.floor(total / DAY);
  return { weekday: (((weekday + days) % 7) + 7) % 7, minutes: total - days * DAY };
}

/**
 * Local {kind, weekday, time} -> the API's UTC {kind, time, weekday}
 * (weekday null for daily). The offset is read once, for now.
 */
export function toUtcSchedule({ kind, weekday = null, time } = {}, offset = localOffset, now = new Date()) {
  const minutes = parseTime(time);
  const off = offsetAt(offset, now);
  const s = shift(isWeekday(weekday) ? weekday : 0, minutes ?? 0, -off);
  return { kind, time: timeText(s.minutes), weekday: kind === 'weekly' ? s.weekday : null };
}

/** The API's UTC schedule -> local {kind, time, weekday}. */
export function toLocalSchedule(schedule, offset = localOffset, now = new Date()) {
  const minutes = parseTime(schedule?.time);
  const off = offsetAt(offset, now);
  const s = shift(isWeekday(schedule?.weekday) ? schedule.weekday : 0, minutes ?? 0, off);
  return { kind: schedule?.kind, time: timeText(s.minutes), weekday: schedule?.kind === 'weekly' ? s.weekday : null };
}

/** "Every day at 07:30" / "Every Monday at 07:30" in local time. */
export function scheduleText(schedule, offset = localOffset, now = new Date()) {
  if (!schedule || parseTime(schedule.time) == null) return TEXTS.unknown_schedule;
  if (schedule.kind === 'daily') return `Every day at ${toLocalSchedule(schedule, offset, now).time}`;
  if (schedule.kind === 'weekly' && isWeekday(schedule.weekday)) {
    const l = toLocalSchedule(schedule, offset, now);
    return `Every ${WEEKDAYS[l.weekday]} at ${l.time}`;
  }
  return TEXTS.unknown_schedule;
}

/** Local calendar fields of an instant, from the offset at that instant. */
function localFields(date, offset) {
  const d = new Date(date.getTime() + offsetAt(offset, date) * 60_000);
  return { y: d.getUTCFullYear(), m: d.getUTCMonth(), d: d.getUTCDate(), wd: (d.getUTCDay() + 6) % 7, minutes: d.getUTCHours() * 60 + d.getUTCMinutes() };
}

/** "Today at 07:30", "Tomorrow at …", "Yesterday at …", "Thu 24 Dec at …" (+ the year when it differs); '' for nothing. */
export function formatWhen(iso, { now = new Date(), offset = localOffset } = {}) {
  if (typeof iso !== 'string' || !iso) return '';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  const f = localFields(at, offset);
  const n = localFields(now, offset);
  const dayNo = (x) => Date.UTC(x.y, x.m, x.d) / 86_400_000;
  const diff = dayNo(f) - dayNo(n);
  const time = timeText(f.minutes);
  if (diff === 0) return `Today at ${time}`;
  if (diff === 1) return `Tomorrow at ${time}`;
  if (diff === -1) return `Yesterday at ${time}`;
  return `${SHORT_DAYS[f.wd]} ${f.d} ${MONTHS[f.m]}${f.y !== n.y ? ` ${f.y}` : ''} at ${time}`;
}

/** The wording of an error code; an unknown code reads as a failed run (never the code). */
export function errorText(code) {
  return Object.prototype.hasOwnProperty.call(ERROR_TEXTS, code) ? ERROR_TEXTS[code] : ERROR_TEXTS.run_failed;
}

/** The last run of a routine: {text, detail, tone: none|running|ok|warn|error|off}. */
export function lastRunText(r) {
  const last = statusText(r);
  // Switched off for its agent: the server keeps that reason whatever the run
  // that was in flight then recorded (completed, canceled...).
  if (r?.enabled === false && r.last_error === 'agent_unavailable' && r.last_status !== 'running') {
    return { ...last, detail: TEXTS.disabled_agent };
  }
  return last;
}

function statusText(r) {
  switch (r?.last_status) {
    case 'running': return { text: 'Running…', detail: '', tone: 'running' };
    case 'completed': return { text: 'Completed', detail: '', tone: 'ok' };
    case 'canceled': return { text: 'Canceled', detail: '', tone: 'warn' };
    case 'failed': return { text: 'Failed', detail: errorText(r.last_error), tone: 'error' };
    case 'disabled': {
      const detail = (Number(r.failures) || 0) >= LIMITS.failures ? TEXTS.disabled_failures
        : r.last_error === 'agent_unavailable' ? TEXTS.disabled_agent : TEXTS.disabled;
      return { text: 'Switched off', detail, tone: 'off' };
    }
    // no status but a run time: switched on again after being switched off (the server clears the status)
    default: return r?.last_run_at ? { text: '', detail: '', tone: 'none' } : { text: 'Not run yet', detail: '', tone: 'none' };
  }
}

// C0/C1 controls (CR included) and lone surrogates; tab and line feed are text
const CONTROL_RE = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/**
 * Check a routine form -> {field: text}; empty when it may be sent.
 * form = {name, agent_ref, prompt, kind, weekday, time, enabled} (local time).
 * `taken` is a lower-cased set of the user's other routine names.
 */
export function validateRoutine(form, { taken = new Set() } = {}) {
  const errors = {};
  const name = String(form?.name ?? '');
  if (!NAME_RE.test(name)) errors.name = TEXTS.name;
  else if (taken.has(name.toLowerCase())) errors.name = TEXTS.name_taken;
  const prompt = typeof form?.prompt === 'string' ? form.prompt : '';
  if (CONTROL_RE.test(prompt)) errors.prompt = TEXTS.control;
  // code points, as the server counts (an emoji is one, not two UTF-16 units)
  else if (!prompt.trim() || [...prompt].length > LIMITS.prompt) errors.prompt = TEXTS.prompt;
  if (form?.kind !== 'daily' && form?.kind !== 'weekly') errors.kind = TEXTS.kind;
  else if (form.kind === 'weekly' && !isWeekday(form.weekday)) errors.weekday = TEXTS.weekday;
  if (parseTime(form?.time) == null) errors.time = TEXTS.time;
  return errors;
}

/** The POST / PUT body from a (checked) local form: exactly the five keys, the schedule in UTC. */
export function routinePayload(form, offset = localOffset, now = new Date()) {
  const s = toUtcSchedule({ kind: form.kind, weekday: form.weekday, time: form.time }, offset, now);
  const schedule = s.kind === 'weekly' ? { kind: 'weekly', time: s.time, weekday: s.weekday } : { kind: s.kind, time: s.time };
  return { name: form.name, agent_ref: form.agent_ref || null, prompt: form.prompt, schedule, enabled: form.enabled === true };
}

/** A stored routine as a PUT body (the schedule stays as stored, UTC), with `over` applied. */
export function bodyOf(r, over = {}) {
  const s = r?.schedule || {};
  const schedule = s.kind === 'weekly' ? { kind: 'weekly', time: s.time, weekday: s.weekday } : { kind: s.kind, time: s.time };
  return { name: r.name, agent_ref: r.agent_ref ?? null, prompt: r.prompt, schedule, enabled: r.enabled === true, ...over };
}

export function anyRunning(list) {
  return Array.isArray(list) && list.some((r) => r?.last_status === 'running');
}

/**
 * The agent select of the editor: the orchestrator, my agents and the admin
 * agents as the conversation picker offers them for BASIC access (a routine
 * runs with basic access); a stored ref that is not offered shows as a
 * disabled "Unavailable" option.
 */
export function agentGroups(catalog, mine, current = null, currentName = '') {
  const basicCatalog = catalog ? { ...catalog, agents: (catalog.agents || []).filter((a) => !isAdvanced(a)) } : catalog;
  return pickerGroups(basicCatalog, (mine || []).filter((a) => !isAdvanced(a)), current, currentName, { access: 'basic' });
}
