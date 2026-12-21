// Team channels: the pure part (no DOM, no fetch), imported as is by the
// jsdom tests. Fixed texts, the @mention token at the caret, the queue strip,
// the confirmation question, the hash routes and the message list merge.

export const TEXTS = {
  notice: 'Everything in this channel is visible to all its members, the agents\u2019 answers included. An agent runs as the person who mentioned it.',
  placeholder: 'Message the channel; @mention an agent to ask it',
  hint: 'Enter to send, Shift+Enter for a new line. Type @ to mention an agent; only mentioned agents answer.',
  run: 'Run',
  decline: 'Don\u2019t run',
  empty: 'No messages yet. Say hello, or @mention an agent to ask it something.',
  loadFailed: 'The channel could not be loaded.',
  notFound: 'That channel does not exist, or you are not a member.',
  sendFailed: 'The message could not be sent.',
  confirmFailed: 'The answer could not be sent.',
  joinFailed: 'This invite link does not work.',
  createFailed: 'The channel could not be created.',
  name: 'A name of 1 to 120 characters on one line is required.',
  searchMin: 'Type at least 3 characters of a name or e-mail.',
  searchNone: 'Nobody found.',
  searchFailed: 'The search failed.',
  inviteNone: 'No invite link. Create one to let people join without being added.',
  inviteActive: 'An invite link is active. Reset it to get a new link; the old one stops working.',
  inviteOnce: 'Copy the link now: it is shown only once.',
  copied: 'Link copied.',
  copyFailed: 'The link could not be copied; select it and copy it by hand.',
  showOrigin: 'Show the message it started from',
  originGone: 'That message is not loaded here.',
  notAnswering: 'Does not answer while a member lacks advanced access.',
  safe: 'Safe for channels',
  confirmDelete: 'The channel, its messages and its files are removed for every member. This cannot be undone.',
  confirmLeave: 'You no longer see the channel. Someone has to add you again, or you join by an invite link.',
  earlier: 'Show earlier messages',
  earlierLoading: 'Loading earlier messages\u2026',
  earlierFailed: 'The earlier messages could not be loaded.',
  stop: 'Stop',
  stopFailed: 'The mention could not be stopped.',
};

/** The server's page of channel messages: the newest 200, or the 200 before a position. */
export const CHANNEL_PAGE = 200;

/** Whether a page of messages may have more before it (it came back full). */
export function hasEarlier(page) {
  return Array.isArray(page) && page.length >= CHANNEL_PAGE;
}

/** The lowest position of a message list (0 when none). */
export function firstPosition(list) {
  let min = 0;
  for (const m of Array.isArray(list) ? list : []) {
    const p = Number(m?.position);
    if (Number.isFinite(p) && p > 0 && (!min || p < min)) min = p;
  }
  return min;
}

const STATUS_WORDS = { queued: 'queued', awaiting_confirm: 'waiting for confirmation', running: 'running' };
const OPEN_STATUSES = new Set(['queued', 'awaiting_confirm', 'running']);

/** How a mention ended without (a whole) turn, by the runner's error code (status skipped or failed). */
export const OUTCOME_TEXTS = {
  too_many_waiting: 'Too many mentions waiting for confirmation',
  too_many_open: 'Too many mentions are open in this channel',
  credential_required: 'Sign in again: this request expired',
  canceled: 'Stopped',
  timeout: 'Stopped: it took longer than 10 minutes',
};
const OUTCOME_STATUS = {
  too_many_waiting: 'skipped', too_many_open: 'skipped', credential_required: 'failed', canceled: 'failed', timeout: 'failed',
};
/** The outcomes of a mention that was stopped (it may have run in part); the others never ran. */
const STOPPED = new Set(['canceled', 'timeout']);
export const MAX_OUTCOMES_SHOWN = 3;

/** The fixed text of a stopped turn by its error code ('canceled' | 'timeout'), '' otherwise. */
export function stoppedText(code) {
  return STOPPED.has(code) ? OUTCOME_TEXTS[code] : '';
}

/**
 * Whether `principal` may stop a mention: it is still open (queued, waiting
 * for confirmation or running) and they asked for it or own the channel.
 */
export function canStop(m, principal, channel) {
  if (!m || typeof m !== 'object' || !principal || !OPEN_STATUSES.has(m.status)) return false;
  return m.requested_by === principal || channel?.role === 'owner' || (!!channel?.owner && channel.owner === principal);
}

/** The fixed text of a mention that ended with one of the worded outcomes; '' otherwise. */
export function outcomeText(m) {
  if (!m || typeof m !== 'object' || typeof m.error !== 'string') return '';
  const want = OUTCOME_STATUS[m.error];
  return want && m.status === want ? OUTCOME_TEXTS[m.error] : '';
}

/** A string field of the server, or '' (never a non-string). */
const str = (v) => (typeof v === 'string' ? v : '');

/** "@x handed this to @y" for a hand-off (handed_off_by set), '' for a person's own mention. */
export function handOffText(m) {
  const by = str(m?.handed_off_by);
  return by ? `@${by} handed this to @${String(m.agent || 'agent')}` : '';
}

/** The channel routes: '#/ch/<id>', and the invite link '#/join/<token>' (the server's form,
 * channels_store.invite_url: the token stays in the fragment, so it never reaches a server log);
 * '#join=<token>' is read as well. */
export function parseChannelHash(hash) {
  const h = String(hash || '');
  let m = /^#\/ch\/([^/?#]+)/.exec(h);
  if (m) return { view: 'channel', id: safeDecode(m[1]) };
  m = /^#join=([^&#]+)/.exec(h) || /^#\/join\/([^/?#]+)/.exec(h);
  if (m) return { view: 'join', token: safeDecode(m[1]) };
  return null;
}

/** The invite link as a person can paste it: the server answers '<public base>/chat#/join/<token>',
 * relative ('/chat#/join/<token>') when no public base URL is set; made absolute on this origin. */
export function absoluteInviteUrl(url, origin) {
  const u = String(url || '');
  if (!u) return '';
  try { return new URL(u, origin).href; } catch { return u; }
}
function safeDecode(s) { try { return decodeURIComponent(s); } catch { return s; } }
export const channelHash = (id) => `#/ch/${encodeURIComponent(id)}`;

/** A channel name: trimmed, 1..120 characters, one line, no control characters. '' when fine.
 * Counted as the server counts it, in UTF-16 units (HANA's NVARCHAR counts a character outside
 * the BMP as two): JS `.length` is that count, so 60 such characters pass and 61 do not. */
export function validateChannelName(name) {
  const v = typeof name === 'string' ? name.trim() : '';
  if (!v || v.length > 120 || /[\u0000-\u001f\u007f]/.test(v)) return TEXTS.name;
  return '';
}

/** The wait before reconnect attempt `n` (0 = the first): 1 s doubling to a 30 s ceiling. */
export function reconnectDelay(n) {
  const k = Number.isInteger(n) && n > 0 ? Math.min(n, 5) : 0;
  return Math.min(30000, 1000 * 2 ** k);
}

/** The members button's accessible name: 'Members: 1 person, 2 agents'; 'Members' with nobody. */
export function membersLabel(people, agents) {
  if (!people) return 'Members';
  return `Members: ${people} ${people === 1 ? 'person' : 'people'}, ${agents} ${agents === 1 ? 'agent' : 'agents'}`;
}

// The server's rule (agents/webchat/channel_rules.py `parse_mentions`), mirrored exactly:
// an '@' counts only at the start of the text or after whitespace (Python's str.isspace),
// and the agent's name must not go on with a letter, a digit (str.isalnum), '_' or '-'.
const PY_SPACE = /^[\s\x1c-\x1f\x85]$/u;
/** Whitespace as Python's str.isspace sees it (JS \s also holds U+FEFF, Python does not). */
export const isSpaceChar = (ch) => typeof ch === 'string' && ch !== '\ufeff' && PY_SPACE.test(ch);
const NAME_GOES_ON = /^[\p{L}\p{N}_-]$/u;
/** Whether the character after a name continues it (so the '@name' is no mention). */
const continuesName = (ch) => typeof ch === 'string' && ch !== '' && NAME_GOES_ON.test(ch);

/**
 * The @mention being typed at the caret: {start, query} where `start` is the
 * index of the '@' and `query` the characters between it and the caret; null
 * when the caret is not inside a mention. The '@' must start the text or
 * follow whitespace, as on the server (an e-mail address or '(@x' is no mention).
 */
export function mentionQuery(text, caret) {
  const t = String(text ?? '');
  const end = Number.isInteger(caret) ? Math.max(0, Math.min(caret, t.length)) : t.length;
  for (let i = end - 1; i >= 0 && end - i <= 65; i--) {
    const ch = t[i];
    if (ch === '@') {
      if (i > 0 && !isSpaceChar(t[i - 1])) return null;
      return { start: i, query: t.slice(i + 1, end) };
    }
    if (/\s/.test(ch)) return null;
  }
  return null;
}

/** The channel agents that match a query: name prefix first, then contains; case-insensitive; at most `max`. */
export function matchAgents(agents, query, max = 8) {
  const q = String(query || '').toLowerCase();
  const list = (Array.isArray(agents) ? agents : []).filter((a) => a && typeof a.name === 'string' && a.name);
  const prefix = list.filter((a) => a.name.toLowerCase().startsWith(q));
  const inner = q ? list.filter((a) => !a.name.toLowerCase().startsWith(q) && a.name.toLowerCase().includes(q)) : [];
  return [...prefix, ...inner].slice(0, max);
}

/** Replace the mention at [start, caret) with '@name ' -> {text, caret}. */
export function applyMention(text, start, caret, name) {
  const t = String(text ?? '');
  const after = t.slice(caret);
  const insert = `@${name}${after.startsWith(' ') ? '' : ' '}`;
  const next = t.slice(0, start) + insert + after;
  const pos = start + insert.length + (after.startsWith(' ') ? 1 : 0);
  return { text: next, caret: pos };
}

/**
 * A text split at the mentions of known agents -> [{text, mention}] for
 * highlighting; never markup. The server's rule: the '@' at the start or after
 * whitespace, the name case-insensitive (longest first) and not continued by a
 * letter, digit, '_' or '-'.
 */
export function mentionSegments(text, names) {
  const t = String(text ?? '');
  const known = (Array.isArray(names) ? names : []).filter((n) => typeof n === 'string' && n).sort((a, b) => b.length - a.length);
  if (!known.length || !t.includes('@')) return [{ text: t, mention: false }];
  const lower = known.map((n) => n.toLowerCase());
  const out = [];
  let buf = '';
  let i = 0;
  while (i < t.length) {
    if (t[i] === '@' && (i === 0 || isSpaceChar(t[i - 1]))) {
      const rest = t.slice(i + 1);
      const k = lower.findIndex((n) => rest.slice(0, n.length).toLowerCase() === n
        && !continuesName(String.fromCodePoint(rest.codePointAt(n.length) ?? 0x20)));
      if (k >= 0) {
        if (buf) out.push({ text: buf, mention: false });
        buf = '';
        const len = known[k].length + 1;
        out.push({ text: t.slice(i, i + len), mention: true });
        i += len;
        continue;
      }
    }
    buf += t[i];
    i += 1;
  }
  if (buf) out.push({ text: buf, mention: false });
  return out;
}

/** The mentions still in the queue, in order: {running: [...], waiting: [...]} of mention objects. */
export function queueOf(mentions) {
  const list = (Array.isArray(mentions) ? mentions : []).filter((m) => m && typeof m === 'object');
  return {
    running: list.filter((m) => m.status === 'running'),
    waiting: list.filter((m) => m.status === 'queued' || m.status === 'awaiting_confirm'),
  };
}

/**
 * "Running: @x · Waiting: @y (handed off by @x), @z (waiting for confirmation) · Not run: @w (<outcome>)";
 * '' when there is nothing to say. `watched` (a Set of mention ids, optional) limits "Not run" to
 * mentions this view saw open, so an old outcome of the channel's history does not stay in the strip;
 * at most MAX_OUTCOMES_SHOWN, the newest.
 */
export function queueText(mentions, watched = null) {
  const q = queueOf(mentions);
  const name = (m) => {
    const notes = [];
    const by = str(m.handed_off_by);
    if (by) notes.push(`handed off by @${by}`);
    if (m.status === 'awaiting_confirm') notes.push(STATUS_WORDS.awaiting_confirm);
    return `@${String(m.agent || 'agent')}${notes.length ? ` (${notes.join(', ')})` : ''}`;
  };
  const bits = [];
  if (q.running.length) bits.push(`Running: ${q.running.map(name).join(', ')}`);
  if (q.waiting.length) bits.push(`Waiting: ${q.waiting.map(name).join(', ')}`);
  const ended = (Array.isArray(mentions) ? mentions : [])
    .filter((m) => m && outcomeText(m) && (!watched || watched.has(String(m.id))))
    .slice(-MAX_OUTCOMES_SHOWN);
  const said = (list) => list.map((m) => `@${String(m.agent || 'agent')} (${outcomeText(m)})`).join(', ');
  const notRun = ended.filter((m) => !STOPPED.has(m.error));
  const stopped = ended.filter((m) => STOPPED.has(m.error));
  if (notRun.length) bits.push(`Not run: ${said(notRun)}`);
  if (stopped.length) bits.push(`Ended: ${said(stopped)}`);
  return bits.join(' \u00b7 ');
}

/** The question of the confirmation card. */
export function confirmText(agent, members) {
  const n = Number(members);
  const who = Number.isInteger(n) && n > 1 ? `all ${n} members` : 'all members';
  return `@${String(agent || 'agent')} acts in SAP as you (it may read and change data); its answer is visible to ${who}. Run?`;
}

/** The mentions that wait for THIS person's answer (requested_by is the signed-in principal). */
export function awaitingFor(mentions, principal) {
  if (!principal) return [];
  return (Array.isArray(mentions) ? mentions : []).filter((m) => m && m.status === 'awaiting_confirm' && m.requested_by === principal);
}

/** Merge messages by id (incoming wins), sorted by position (then created_at). */
export function mergeMessages(list, incoming) {
  const by = new Map();
  for (const m of Array.isArray(list) ? list : []) if (m && m.id != null) by.set(String(m.id), m);
  for (const m of Array.isArray(incoming) ? incoming : []) if (m && m.id != null) by.set(String(m.id), { ...(by.get(String(m.id)) || {}), ...m });
  return [...by.values()].sort((a, b) => (Number(a.position) || 0) - (Number(b.position) || 0)
    || String(a.created_at || '').localeCompare(String(b.created_at || '')));
}

/** Merge mention rows by id (incoming fields win), the order of first appearance kept. */
export function mergeMentions(list, incoming) {
  const out = (Array.isArray(list) ? list : []).filter((m) => m && m.id != null).map((m) => ({ ...m }));
  for (const m of Array.isArray(incoming) ? incoming : [incoming]) {
    if (!m || typeof m !== 'object' || m.id == null) continue;
    const i = out.findIndex((x) => String(x.id) === String(m.id));
    if (i >= 0) out[i] = { ...out[i], ...m };
    else out.push({ ...m });
  }
  return out;
}

/** The highest position of a message list (0 when none). */
export function lastPosition(list) {
  let max = 0;
  for (const m of Array.isArray(list) ? list : []) {
    const p = Number(m?.position);
    if (Number.isFinite(p) && p > max) max = p;
  }
  return max;
}

/** Two letters for an avatar. */
export function initials(name) {
  const words = String(name || '').trim().split(/[\s._@-]+/).filter(Boolean);
  if (!words.length) return '?';
  const first = Array.from(words[0])[0] || '';
  const second = words.length > 1 ? (Array.from(words[words.length - 1])[0] || '') : (Array.from(words[0])[1] || '');
  return (first + second).toUpperCase();
}

/** "3 unread" for a badge's label; '' at zero or for a value that is no count. */
export function unreadLabel(n) {
  return Number.isInteger(n) && n > 0 ? `${n} unread` : '';
}

/** HH:MM of an ISO time in local time, '' for garbage. */
export function timeOf(iso) {
  const d = new Date(String(iso || ''));
  if (Number.isNaN(d.getTime())) return '';
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}
