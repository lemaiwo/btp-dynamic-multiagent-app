// Connectors (the user's own accounts and the admin's shared tools), pure:
// the fixed texts, the status wording of a connector, the sign-in rules and
// the rules of a confirmation card (what it shows, how its buttons are named,
// what each status says). No DOM, no fetch: the jsdom tests import it as is.
// Nothing of the server is ever markup: the renderers insert these strings
// and the server's values as text nodes only.

export const LIMITS = { enabled: 10, agent: 10 };

/** Fixed texts; a value never appears in them. */
export const TEXTS = {
  title: 'Connectors',
  intro: 'Accounts and tools your agents may use in your own conversations: the orchestrator and your personal agents. Nothing is sent or changed until you confirm it on a card.',
  empty: 'The admin offers no connectors yet.',
  load_failed: 'The connectors could not be loaded.',
  notice: 'What you connect is read by the AI model: its content (mail, calendar entries, messages, files) can appear in answers and in this conversation\u2019s history. Nothing is sent, posted or uploaded until you confirm it on a card.',
  use: 'Use in my conversations',
  sign_in: 'Sign in',
  sign_in_again: 'Sign in again',
  disconnect: 'Disconnect',
  waiting: 'Waiting for the sign-in window\u2026',
  popup_blocked: 'The sign-in window was blocked. Allow pop-ups for this site and try again.',
  signin_timeout: 'The sign-in did not finish. Try again.',
  signed_in: 'Signed in.',
  enable_failed: 'The change could not be saved.',
  limit: 'You can enable at most 10 connectors',
  limit_hint: 'You have enabled 10 connectors: switch one off to use another.',
  disconnect_title: 'Disconnect?',
  disconnect_failed: 'The connector could not be disconnected.',
  disconnected: 'Disconnected.',
  revoke_hint: 'This removes the sign-in from this app. To withdraw the permission itself, remove the app in your Microsoft or Google account settings.',
  mcp_shared_key: 'Admin agents that use the same server with your sign-in lose it too.',
  advanced: 'Advanced',
  unavailable: 'No longer available',
  unavailable_hint: 'The admin no longer offers this connector to you. Remove it to free its place.',
  remove: 'Remove',
  removed: 'Removed.',
  remove_failed: 'The connector could not be removed.',
  // the agent editor
  agent_field: 'Connectors',
  agent_sub: 'Accounts and tools this agent may use in your conversations. Connectors you have not enabled are skipped.',
  agent_all: 'All my connectors',
  agent_some: 'Only these',
  agent_none_offered: 'The admin offers no connectors yet.',
  agent_not_enabled: 'Not enabled on the Connectors page',
  agent_limit: 'Pick at most 10 connectors.',
  agent_server: 'A picked connector is not available to you. Pick again.',
  // the conversation's connector part
  part_lead: 'needs a sign-in before the agents can use it.',
  part_connected: 'Connected. Send your message again to let the agents use it.',
  // the confirmation card
  card_waiting: 'Waiting for you. Nothing has been sent.',
  card_sending: 'Sending\u2026',
  card_declined: 'Not sent: you chose not to send it.',
  card_expired: 'Expired: nothing was sent. Ask again if you still want it.',
  card_unknown: 'The outcome is unknown: check before you try again.',
  card_done: 'Done.',
  card_failed: 'Not sent.',
  card_decide_failed: 'Your decision could not be sent. Try again.',
  card_unreadable: 'This request could not be read.',
  card_body: 'Message',
  card_account: 'From account',
  card_shared_account: 'Shared access (not your account)',
  dont_send: 'Don\u2019t send',
  dont_create: 'Don\u2019t create',
  dont_change: 'Don\u2019t change',
  keep_meeting: 'Keep the meeting',
  dont_run: 'Don\u2019t run',
  dont_post: 'Don\u2019t post',
  dont_upload: 'Don\u2019t upload',
  // a declined card, worded for its action when the server sends no text
  declined_create: 'Not created: you chose not to create the meeting.',
  declined_change: 'Not changed: you chose not to change the meeting.',
  declined_cancel: 'Not cancelled: you kept the meeting.',
  declined_run: 'Not run: you chose not to run it.',
  declined_post: 'Not posted: you chose not to post it.',
  declined_upload: 'Not uploaded: you chose not to upload it.',
};

const TYPE_LABELS = {
  mcp: 'MCP server',
  outlook_mail: 'Outlook mail',
  outlook_calendar: 'Outlook calendar',
  gmail: 'Gmail',
  agent_tools: 'Admin agent tools',
  teams: 'Microsoft Teams',
  sharepoint: 'SharePoint',
};
export function typeLabel(type) { return TYPE_LABELS[type] || 'Connector'; }

const KINDS = new Set(['personal', 'single_sign_on', 'shared', 'agent_tools']);
const STATUSES = new Set(['not_enabled', 'needs_sign_in', 'connected', 'sign_in_expired', 'needs_consent', 'single_sign_on', 'shared', 'agent_tools', 'unavailable']);
/** The statuses that a sign-in clears. */
export const SIGN_IN_STATUSES = new Set(['needs_sign_in', 'sign_in_expired', 'needs_consent']);

const str = (v) => (typeof v === 'string' ? v : '');

/** One item of GET /my/connectors, every field checked; null when it has no id. */
export function normalizeItem(it) {
  if (!it || typeof it !== 'object' || (typeof it.id !== 'string' && typeof it.id !== 'number')) return null;
  return {
    id: String(it.id),
    slug: str(it.slug),
    type: str(it.type),
    name: str(it.name) || str(it.slug) || 'Connector',
    description: str(it.description),
    audience: it.audience === 'advanced' ? 'advanced' : 'everyone',
    kind: KINDS.has(it.kind) ? it.kind : 'personal',
    enabled: it.enabled === true,
    status: STATUSES.has(it.status) ? it.status : (it.enabled === true ? 'needs_sign_in' : 'not_enabled'),
    account: it.status === 'connected' && typeof it.account === 'string' && it.account ? it.account : null,
    shares_sign_in: (Array.isArray(it.shares_sign_in) ? it.shares_sign_in : []).filter((x) => typeof x === 'string' || typeof x === 'number').map(String),
  };
}

/** GET /my/connectors -> {limit, items}; an odd answer is an empty list. */
export function normalizeConnectors(answer) {
  const a = answer && typeof answer === 'object' ? answer : {};
  const n = Number(a.limits?.enabled);
  return {
    limit: Number.isInteger(n) && n > 0 ? n : LIMITS.enabled,
    items: (Array.isArray(a.connectors) ? a.connectors : []).map(normalizeItem).filter(Boolean),
  };
}

export const enabledCount = (items) => (items || []).filter((i) => i.enabled).length;

/** The status line of a connector: {text, tone}; the account is the server's label, inserted as text. */
export function statusText(item) {
  switch (item?.status) {
    case 'connected': return { text: item.account ? `Connected as ${item.account}` : 'Connected', tone: 'ok' };
    case 'needs_sign_in': return { text: 'Sign-in needed', tone: 'warn' };
    case 'sign_in_expired': return { text: 'Sign-in expired', tone: 'warn' };
    case 'needs_consent': return { text: 'Sign in again to allow what this connector needs', tone: 'warn' };
    case 'single_sign_on': return { text: 'Uses your sign-in to this app', tone: 'ok' };
    case 'shared': return { text: 'Shared access, not your own account', tone: 'info' };
    case 'agent_tools': return { text: 'Tools of an admin agent, with the admin\u2019s connections', tone: 'info' };
    case 'unavailable': return { text: TEXTS.unavailable, tone: 'warn' };
    default: return { text: 'Not enabled', tone: 'off' };
  }
}

/** Enabled once, no longer offered to the user: only Remove (PUT {enabled: false}) applies; it still counts against the limit. */
export const isUnavailable = (item) => item?.status === 'unavailable';
/** A sign-in button is offered: enabled, a personal account, not signed in (or expired, or lacking a permission). */
export const needsSignIn = (item) => !!item && item.enabled && item.kind === 'personal' && SIGN_IN_STATUSES.has(item.status);
/** The sign-in button's label: "Sign in" the first time, "Sign in again" after. */
export const signInLabel = (item) => (item?.status === 'needs_sign_in' ? TEXTS.sign_in : TEXTS.sign_in_again);
/** A token of the user exists for it (a personal connector that was signed in once). */
export const canDisconnect = (item) => !!item && item.kind === 'personal' && ['connected', 'sign_in_expired', 'needs_consent'].includes(item.status);
// the types that read the user's own content (mail, calendar entries, messages, files)
const CONTENT_TYPES = new Set(['outlook_mail', 'outlook_calendar', 'gmail', 'teams', 'sharepoint']);
/** The notice before the first sign-in of a connector that reads the user's content. */
export const showsNotice = (item) => !!item && item.status === 'needs_sign_in' && CONTENT_TYPES.has(item.type);

/** The names of the other connectors one sign-in serves (in the list's order). */
export function sharedNames(item, items) {
  const ids = new Set(item?.shares_sign_in || []);
  // the server may name the other entries by id or by slug: either matches
  return (items || []).filter((i) => i.id !== item?.id && (ids.has(i.id) || ids.has(i.slug))).map((i) => i.name);
}
export function sharesText(names) {
  return names.length ? `Same sign-in as ${names.join(', ')}` : '';
}

/** The question before a disconnect: {title, text}. Names are the admin's, inserted as text. */
export function disconnectText(item, items) {
  const others = sharedNames(item, items);
  const lines = [others.length
    ? `${[item.name, ...others].slice(0, -1).join(', ')} and ${others.at(-1)} share one sign-in: all of them are disconnected.`
    : `${item.name} is disconnected; your agents can no longer use it until you sign in again.`];
  lines.push('Requests waiting for your confirmation on these connectors expire.');
  if (item.type === 'mcp') lines.push(TEXTS.mcp_shared_key);
  lines.push(TEXTS.revoke_hint);
  return { title: TEXTS.disconnect_title, text: lines.join(' ') };
}

/** The URL the sign-in window opens (the server answers a redirect to the provider). */
export const signInPath = (id) => `/chat/api/my/connectors/${encodeURIComponent(id)}/sign-in`;

// ---------------------------------------------------------- the agent editor field
/**
 * The Connectors value of a personal agent: null = every connector the user
 * enabled, or a list of at most 10 distinct ids. -> a fixed text, or ''.
 */
export function validateAgentConnectors(value) {
  if (value === null || value === undefined) return '';
  if (!Array.isArray(value) || value.length > LIMITS.agent || new Set(value).size !== value.length) return TEXTS.agent_limit;
  return '';
}

// ---------------------------------------------------------- the confirmation card
const CARD_STATUSES = new Set(['pending', 'sending', 'done', 'declined', 'expired', 'failed', 'unknown']);
export const CARD_ID_RE = /^[0-9a-f-]{1,36}$/;

/** A value of a card field as one string: text, a number, or a list joined by ", ". */
function fieldValue(v) {
  if (typeof v === 'string') return v;
  if (typeof v === 'number' && Number.isFinite(v)) return String(v);
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  if (Array.isArray(v)) return v.map(fieldValue).filter((x) => x !== '' && x !== '\u2014').join(', ');
  return '\u2014'; // null: shown as a dash, never as an empty line
}

/**
 * A Card of the contract, every field checked (an odd value reads as empty,
 * never as markup): {id, connector: {id, name, type, kind}, action, title, account,
 * fields: [{label, value}], body, connector_type, status, outcome, created_at, expires_at,
 * decided_at, digest}. null when it has no usable id.
 */
export function normalizeCard(raw) {
  const c = raw && typeof raw === 'object' ? raw : null;
  if (!c || typeof c.id !== 'string' || !CARD_ID_RE.test(c.id)) return null;
  const conn = c.connector && typeof c.connector === 'object' ? c.connector : {};
  const outcome = c.outcome && typeof c.outcome === 'object'
    ? { code: str(c.outcome.code), message: str(c.outcome.message) } : null;
  return {
    id: c.id,
    connector: { id: conn.id == null ? '' : String(conn.id), name: str(conn.name), type: str(conn.type), kind: KINDS.has(conn.kind) ? conn.kind : '' },
    connector_type: str(c.connector_type) || str(conn.type),
    action: str(c.action),
    title: str(c.title) || 'Request',
    account: str(c.account),
    fields: (Array.isArray(c.fields) ? c.fields : []).filter((f) => f && typeof f === 'object')
      .map((f) => ({ label: str(f.label) || '\u2014', value: fieldValue(f.value) })),
    body: typeof c.body === 'string' ? c.body : '',
    status: CARD_STATUSES.has(c.status) ? c.status : 'pending',
    outcome,
    created_at: str(c.created_at),
    expires_at: str(c.expires_at),
    decided_at: str(c.decided_at),
    digest: str(c.digest),
  };
}

const SHARED_KINDS = new Set(['shared', 'agent_tools']);
/**
 * What the account line of a card says, or null for no line: the account the
 * server sent; for a shared or agent_tools connector without one a fixed text
 * (one technical sign-in, never the user's own address); a dash for a
 * personal or single-sign-on connector without one; no line when the kind is
 * unknown (a removed entry: its name already says so).
 */
export function cardAccount(card) {
  if (card?.account) return card.account;
  const kind = card?.connector?.kind;
  if (SHARED_KINDS.has(kind)) return TEXTS.card_shared_account;
  return kind ? '\u2014' : null;
}

/** The card of a `confirm` part: the stored part is answered as the Card (its keys, or under `card`). */
export function cardOfPart(part) {
  if (!part || typeof part !== 'object') return null;
  // the server answers a stored part as {type, id, card: Card | null}: null = the request is gone
  if ('card' in part) return part.card && typeof part.card === 'object' ? normalizeCard(part.card) : null;
  // a Card always has a title: a bare {type, id} is no card (never an empty pending one with buttons)
  if (typeof part.title !== 'string' || !part.title) return null;
  const { type: _t, ...rest } = part;
  return normalizeCard(rest);
}

/** Pending, but past its `expires_at`: shown as expired (the server says so at the next read). */
export function isPastExpiry(card, now = Date.now()) {
  if (!card || card.status !== 'pending' || !card.expires_at) return false;
  const t = Date.parse(card.expires_at);
  return Number.isFinite(t) && t <= now;
}
/** The status the card shows. */
export const shownStatus = (card, now = Date.now()) => (isPastExpiry(card, now) ? 'expired' : card.status);

// the server's closed list of actions (CARD_ACTIONS): the confirm label of each
const CARD_ACTIONS = {
  mail_send: 'Send', mail_send_reply: 'Send', mail_send_draft: 'Send',
  calendar_create_event: 'Create meeting', calendar_update_event: 'Change meeting', calendar_cancel_event: 'Cancel meeting',
  run_tool: 'Run',
  teams_post_message: 'Post', teams_reply_message: 'Post reply', teams_send_chat_message: 'Send',
  files_upload: 'Upload',
};
/**
 * The two buttons of a card, keyed on its action alone: {confirm, decline}.
 * `confirm` is null for "unknown" or any action outside the list: the server
 * refuses to send it, so only the decline is offered.
 */
// the decline button and the declined status of each action; mail, a chat
// message and anything outside the list keep "Don't send" / "Not sent"
const DECLINES = {
  calendar_create_event: [TEXTS.dont_create, TEXTS.declined_create],
  calendar_update_event: [TEXTS.dont_change, TEXTS.declined_change],
  calendar_cancel_event: [TEXTS.keep_meeting, TEXTS.declined_cancel],
  run_tool: [TEXTS.dont_run, TEXTS.declined_run],
  teams_post_message: [TEXTS.dont_post, TEXTS.declined_post],
  teams_reply_message: [TEXTS.dont_post, TEXTS.declined_post],
  // teams_send_chat_message keeps the mail's "Don't send" / "Not sent"
  files_upload: [TEXTS.dont_upload, TEXTS.declined_upload],
};
const actionOf = (card) => (typeof card?.action === 'string' ? card.action : '');
const declineOf = (card) => {
  const a = actionOf(card);
  return Object.hasOwn(DECLINES, a) ? DECLINES[a] : [TEXTS.dont_send, TEXTS.card_declined];
};
export function cardButtons(card) {
  const a = actionOf(card);
  const confirm = Object.hasOwn(CARD_ACTIONS, a) ? CARD_ACTIONS[a] : null;
  return { confirm, decline: declineOf(card)[0] };
}

const OUTCOME_TEXTS = {
  sent: 'Sent.', created: 'Meeting created.', updated: 'Meeting changed.', cancelled: 'Meeting cancelled.', done: 'Done.',
  posted: 'Posted.', uploaded: 'Uploaded.',
  name_taken: 'Not uploaded: a file of this name is already in the folder.',
  file_unavailable: 'Not uploaded: the file is no longer in this conversation.',
  not_allowed: 'Not sent: the connector no longer allows this.',
  connector_unavailable: 'Not sent: the connector is no longer available.',
  disconnected: 'Not sent: the connector was disconnected.',
  sign_in_required: 'Not sent: sign in to the connector again.',
  recipient_not_allowed: 'Not sent: a recipient is not allowed.',
  draft_changed: 'Not sent: the draft changed since this card was made.',
  event_changed: 'Not changed: the meeting changed since this card was made.',
  not_found: 'Not sent: it no longer exists.',
  forbidden: 'Not sent: the account may not do this.',
  throttled: 'Not sent: the service is busy. Ask again in a moment.',
  provider_error: 'Not sent: the service refused it.',
  outcome_unknown: TEXTS.card_unknown,
  // unlike the others it does not mean nothing changed: the tool ran
  tool_error: 'The tool ran and reported an error.',
};

/** What the card says under its fields: {text, tone}. The outcome's message is the server's fixed text. */
export function cardStatusText(card, now = Date.now()) {
  const s = shownStatus(card, now);
  const msg = card?.outcome?.message || OUTCOME_TEXTS[card?.outcome?.code] || '';
  switch (s) {
    case 'pending': return { text: TEXTS.card_waiting, tone: 'wait' };
    case 'sending': return { text: TEXTS.card_sending, tone: 'wait' };
    case 'done': return { text: msg || TEXTS.card_done, tone: 'ok' };
    case 'declined': return { text: card?.outcome?.message || declineOf(card)[1], tone: 'off' };
    case 'expired': return { text: card?.outcome?.message || TEXTS.card_expired, tone: 'off' };
    case 'unknown': return { text: msg || TEXTS.card_unknown, tone: 'warn' };
    default: return { text: msg || TEXTS.card_failed, tone: 'error' };
  }
}

/** Characters as the server counts them: code points. */
export const charCount = (text) => [...String(text ?? '')].length;
export function bodyLabel(body) {
  const n = charCount(body);
  return `${TEXTS.card_body} (${n.toLocaleString('en-US')} ${n === 1 ? 'character' : 'characters'})`;
}

/**
 * A field value as shown: invisible format characters (bidi overrides, zero
 * widths) are made visible as [U+XXXX], so an address or a subject cannot
 * read differently from what is sent.
 */
export function visibleValue(text) {
  return String(text ?? '').replace(/[\u00AD\u061C\u180E\u200B-\u200F\u202A-\u202E\u2060-\u2064\u2066-\u206F\uFEFF]/g,
    (ch) => `[U+${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}]`);
}

/** The connector part of a turn: {connector_id, name, status} checked; null when unusable. */
export function connectorPart(data) {
  const d = data && typeof data === 'object' ? data : {};
  if (d.connector_id == null || !SIGN_IN_STATUSES.has(d.status)) return null;
  return { type: 'connector', connector_id: String(d.connector_id), name: str(d.name) || 'A connector', status: d.status,
    ...(typeof d.connector_type === 'string' ? { connector_type: d.connector_type } : {}) };
}

/** The text of a connector part beside its button. */
export function partText(part) {
  if (part.status === 'sign_in_expired') return `${part.name}: the sign-in has expired.`;
  if (part.status === 'needs_consent') return `${part.name} needs you to sign in again to allow what it needs.`;
  return `${part.name} ${TEXTS.part_lead}`;
}
/** The notice is shown on a part of a first sign-in (the part names no type, or one that reads the user's content). */
export const partShowsNotice = (part) => part?.status === 'needs_sign_in' && (!part.connector_type || CONTENT_TYPES.has(part.connector_type));

export const CONNECTORS_HASH = '#/connectors';
export const isConnectorsHash = (hash) => /^#\/connectors(?:[/?#]|$)/.test(hash || '');
