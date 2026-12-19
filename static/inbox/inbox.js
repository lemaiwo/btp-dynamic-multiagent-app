// The inbox's wording and checks, pure: no DOM, no HTTP. The checks mirror the
// server's rules (agents/workflow_approval_routes.py, agents/step_input.py)
// and add none; the server stays the judge. Lengths count code points.

import { formatWhen } from '../chat/routines.js';

export const LIMITS = Object.freeze({ note: 2000, answer: 20000 });

export const TEXTS = Object.freeze({
  empty_waiting: 'Nothing is waiting for you.',
  empty_decided: 'Nothing has been decided yet.',
  forbidden: 'You need the Agent Approver role to use the inbox.',
  load_failed: 'The inbox could not be loaded. It is tried again in a moment.',
  item_failed: 'This item could not be loaded.',
  pick: 'Select an item to see what it asks.',
  note_long: 'The note can hold at most 2,000 characters.',
  note_control: 'The note must not hold control characters other than line feeds and tabs.',
  answer_empty: 'Type an answer, or decline.',
  answer_long: 'The answer can hold at most 20,000 characters.',
  answer_control: 'The answer must not hold control or format characters other than line feeds and tabs.',
  send_failed: 'The decision could not be sent. Try again.',
});

const KINDS = { approval: 'Approval', input: 'Input' };
export function kindLabel(kind) {
  return Object.prototype.hasOwnProperty.call(KINDS, kind) ? KINDS[kind] : 'Item';
}

/** An answered input is stored as `approved`, a declined one as `rejected`. */
export function statusLabel(status, kind) {
  const input = kind === 'input';
  switch (status) {
    case 'waiting': return 'Waiting';
    case 'approved': return input ? 'Answered' : 'Approved';
    case 'rejected': return input ? 'Declined' : 'Rejected';
    case 'expired': return 'Expired';
    default: return 'Unknown';
  }
}

export function placeOf(item) {
  return typeof item?.item_title === 'string' && item.item_title ? item.item_title : 'Main line';
}

// "Today at 09:05" -> "today at 09:05" inside a sentence; a weekday stays as it is.
function inSentence(when) {
  return /^(Today|Tomorrow|Yesterday) /.test(when) ? when[0].toLowerCase() + when.slice(1) : when;
}
function whenOf(iso, opts) { return inSentence(formatWhen(iso, opts)); }

export function waitingText(item, { now = new Date(), offset } = {}) {
  const w = whenOf(item?.created_at, { now, offset });
  return w ? `Waiting since ${w}` : '';
}

export function expiresText(item, { now = new Date(), offset } = {}) {
  if (!item?.expires_at) return 'Does not expire';
  const w = whenOf(item.expires_at, { now, offset });
  if (!w) return '';
  return new Date(item.expires_at).getTime() <= now.getTime() ? `Expired ${w}` : `Expires ${w}`;
}

export function decidedText(item, { now = new Date(), offset } = {}) {
  const label = statusLabel(item?.status, item?.kind);
  const by = typeof item?.decided_by === 'string' && item.decided_by ? ` by ${item.decided_by}` : '';
  const w = whenOf(item?.decided_at, { now, offset });
  return `${label}${by}${w ? ` · ${w}` : ''}`;
}

/** The toast after a decision the server accepted. */
export function doneText(decision, kind) {
  if (decision === 'approve') return 'Approved.';
  if (decision === 'answer') return 'Answer sent.';
  return kind === 'input' ? 'Declined.' : 'Rejected.';
}

const codePoints = (s) => [...s].length;
// Cc other than line feed and tab (CR included), and lone surrogates.
const NOTE_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cs}/u;
// ... plus format characters and the line / paragraph separators.
const ANSWER_BAD = /[\u0000-\u0008\u000B-\u001F\u007F-\u009F]|\p{Cs}|\p{Cf}|\p{Zl}|\p{Zp}/u;

/** '' when the note may be sent, else the fixed text. A blank note is no note. */
export function checkNote(note) {
  const s = typeof note === 'string' ? note : '';
  if (!s.trim()) return '';
  if (codePoints(s) > LIMITS.note) return TEXTS.note_long;
  if (NOTE_BAD.test(s)) return TEXTS.note_control;
  return '';
}

/** The answer is trimmed first (the server refuses edge whitespace, never trims). */
export function checkAnswer(answer) {
  const s = typeof answer === 'string' ? answer.trim() : '';
  if (!s) return TEXTS.answer_empty;
  if (codePoints(s) > LIMITS.answer) return TEXTS.answer_long;
  if (ANSWER_BAD.test(s)) return TEXTS.answer_control;
  return '';
}

/** Exactly {decision, note?, answer?}: a blank note left out, the answer only with `answer`. */
export function decisionBody(decision, { note, answer } = {}) {
  const body = { decision };
  if (typeof note === 'string' && note.trim()) body.note = note;
  if (decision === 'answer') body.answer = typeof answer === 'string' ? answer.trim() : '';
  return body;
}

/** What an input item adds after its question (the sources), or an approval's whole text. */
export function contextOf(item) {
  const text = typeof item?.text === 'string' ? item.text : '';
  const question = typeof item?.question === 'string' ? item.question : '';
  if (item?.kind === 'input' && question && text.startsWith(question)) return text.slice(question.length).trim();
  return text;
}
