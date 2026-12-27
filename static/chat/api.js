// All HTTP of the chat client. Every call sends X-Requested-With so the
// approuter answers an expired session with 401 (not a redirect fetch cannot
// follow); a 401 anywhere calls `handlers.onUnauthorized` once per page.
// SSE is read from the body of a fetch POST (EventSource cannot POST
// multipart), parsed by `createSSEParser` below.

export const BASE = '/chat/api';

export class ApiError extends Error {
  constructor(status, detail, code, errors = []) {
    super(detail || `HTTP ${status}`);
    this.status = status;
    this.detail = detail || '';
    this.code = code || null;
    // a 422's `detail[]` as [{loc, msg, type}] (never the input), else []
    this.errors = Array.isArray(errors) ? errors : [];
  }
}

const handlers = { onUnauthorized: null };
export function setUnauthorizedHandler(fn) { handlers.onUnauthorized = fn; }

const fetchImpl = (...args) => globalThis.fetch(...args);

export function baseHeaders(extra = {}) {
  return { 'X-Requested-With': 'XMLHttpRequest', ...extra };
}

/** {detail, errors}: the text of a refusal and, for a 422, its `detail[]`. */
async function readError(res) {
  let detail = '';
  let errors = [];
  try {
    const text = await res.text();
    try {
      const j = JSON.parse(text);
      if (typeof j?.detail === 'string') detail = j.detail;
      else if (Array.isArray(j?.detail)) {
        errors = j.detail.filter((d) => d && typeof d === 'object').map((d) => ({
          loc: Array.isArray(d.loc) ? d.loc.map(String) : [],
          msg: typeof d.msg === 'string' ? d.msg : '',
          type: typeof d.type === 'string' ? d.type : '',
        }));
        detail = errors.map((d) => d.msg).filter(Boolean).join('; ');
      } else if (j?.message) detail = String(j.message);
    } catch { detail = text.slice(0, 200); }
  } catch { /* nothing to read */ }
  return { detail, errors };
}

async function fail(res) {
  unauthorized(res);
  const { detail, errors } = await readError(res);
  return new ApiError(res.status, detail, null, errors);
}

function unauthorized(res) {
  if (res.status === 401 && typeof handlers.onUnauthorized === 'function') handlers.onUnauthorized();
}

/**
 * JSON request to a same-origin URL (the Inbox badge uses it for /inbox/api/count).
 * Returns parsed JSON, or null for 204. Throws ApiError.
 */
export async function requestUrl(url, { method = 'GET', body, headers, signal } = {}) {
  const init = { method, headers: baseHeaders(headers), signal, credentials: 'same-origin' };
  if (typeof FormData !== 'undefined' && body instanceof FormData) init.body = body;
  else if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetchImpl(url, init);
  if (!res.ok) throw await fail(res);
  if (res.status === 204) return null;
  const ct = res.headers.get('content-type') || '';
  return ct.includes('json') ? res.json() : res.text();
}

/** JSON request under /chat/api. */
export const request = (path, opts) => requestUrl(BASE + path, opts);

export const getMe = () => request('/me');
/** GET /inbox/api/count -> {waiting: n}: the sidebar's Inbox badge (approvers only). */
export const getInboxCount = () => requestUrl('/inbox/api/count');
export const listConversations = (q = '') =>
  request(`/conversations?limit=50${q ? `&q=${encodeURIComponent(q)}` : ''}`);
export const createConversation = (body = {}) => request('/conversations', { method: 'POST', body });
export const getConversation = (id) => request(`/conversations/${encodeURIComponent(id)}`);
export const patchConversation = (id, body) =>
  request(`/conversations/${encodeURIComponent(id)}`, { method: 'PATCH', body });
export const deleteConversation = (id) =>
  request(`/conversations/${encodeURIComponent(id)}`, { method: 'DELETE' });
export const cancelRun = (id) =>
  request(`/conversations/${encodeURIComponent(id)}/cancel`, { method: 'POST' });

// ---- the context of a conversation (addendum e) ----
/** GET /conversations/{id}/context: who answers, instructions, history, tools, usage. */
export const getContext = (id) => request(`/conversations/${encodeURIComponent(id)}/context`);
/** POST .../context/attachments/{fileId} {excluded}: 409 while a turn runs, 404 for a generated file. */
export const setAttachmentExcluded = (id, fileId, excluded) =>
  request(`/conversations/${encodeURIComponent(id)}/context/attachments/${encodeURIComponent(fileId)}`,
    { method: 'POST', body: { excluded: excluded === true } });

// ---- personal agents and skills, the admin catalogue (addendum c) ----
/** GET /catalog, or /catalog?access=advanced for the developer tier (addendum d). */
export const getCatalog = (access) => request(access === 'advanced' || access === 'basic' ? `/catalog?access=${access}` : '/catalog');
export const listMyAgents = () => request('/my/agents');
export const createMyAgent = (body) => request('/my/agents', { method: 'POST', body });
export const getMyAgent = (id) => request(`/my/agents/${encodeURIComponent(id)}`);
export const updateMyAgent = (id, body) => request(`/my/agents/${encodeURIComponent(id)}`, { method: 'PUT', body });
export const deleteMyAgent = (id) => request(`/my/agents/${encodeURIComponent(id)}`, { method: 'DELETE' });
/** POST /my/agents/draft {description} -> {name, description, instructions}; stores nothing. */
export const draftMyAgent = (description) => request('/my/agents/draft', { method: 'POST', body: { description } });
export const listMySkills = () => request('/my/skills');
export const createMySkill = (body) => request('/my/skills', { method: 'POST', body });
export const getMySkill = (id) => request(`/my/skills/${encodeURIComponent(id)}`);
export const updateMySkill = (id, body) => request(`/my/skills/${encodeURIComponent(id)}`, { method: 'PUT', body });
export const deleteMySkill = (id) => request(`/my/skills/${encodeURIComponent(id)}`, { method: 'DELETE' });

// ---- routines (a scheduled prompt; the schedule is UTC on the wire) ----
export const listRoutines = () => request('/my/routines');
export const createRoutine = (body) => request('/my/routines', { method: 'POST', body });
export const updateRoutine = (id, body) => request(`/my/routines/${encodeURIComponent(id)}`, { method: 'PUT', body });
export const deleteRoutine = (id) => request(`/my/routines/${encodeURIComponent(id)}`, { method: 'DELETE' });
/** POST /my/routines/{id}/run: 202 {started: true}; 409 while it runs. */
export const runRoutine = (id) => request(`/my/routines/${encodeURIComponent(id)}/run`, { method: 'POST' });

// ---- agent memory (owner-scoped: another user's note answers 404) ----
/** GET /my/memory -> {enabled, limits, scopes: [{scope, kind, name, exists, notes}]}. */
export const getMemory = () => request('/my/memory');
export const getMemoryNote = (id) => request(`/my/memory/notes/${encodeURIComponent(id)}`);
/** POST /my/memory/notes {scope, title, content} -> 201 the note; 409 when the scope is full. */
export const createMemoryNote = (body) => request('/my/memory/notes', { method: 'POST', body });
export const updateMemoryNote = (id, body) => request(`/my/memory/notes/${encodeURIComponent(id)}`, { method: 'PUT', body });
export const deleteMemoryNote = (id) => request(`/my/memory/notes/${encodeURIComponent(id)}`, { method: 'DELETE' });
/** DELETE /my/memory: everything; with a scope, only that scope's notes. */
export const forgetMemory = (scope = null) =>
  request(`/my/memory${typeof scope === 'string' && scope ? `?scope=${encodeURIComponent(scope)}` : ''}`, { method: 'DELETE' });
/** PUT /my/memory/settings {enabled} -> {enabled}. */
export const setMemoryEnabled = (enabled) => request('/my/memory/settings', { method: 'PUT', body: { enabled: enabled === true } });

// ---- saved dashboards (owner-scoped: another user's dashboard answers 404) ----
const dash = (id, rest = '') => `/my/dashboards/${encodeURIComponent(id)}${rest}`;
/** GET /my/dashboards -> [Summary], newest first. */
export const listDashboards = () => request('/my/dashboards');
export const getDashboard = (id) => request(dash(id));
/** GET /my/dashboards/agents -> [{ref, name, kind, tier}]: the agents that may refresh a dashboard. */
export const dashboardAgents = () => request('/my/dashboards/agents');
/** POST /my/dashboards/from-file {file_id, title?, agent_ref, refresh_prompt, refresh_mode?, stale_after_minutes?} -> 201 Dashboard. */
export const saveDashboardFromFile = (body) => request('/my/dashboards/from-file', { method: 'POST', body });
/** PATCH with `expected_updated_at` (dashboards.js patchBody); 409 when it changed meanwhile. */
export const patchDashboard = (id, body) => request(dash(id), { method: 'PATCH', body });
export const deleteDashboard = (id) => request(dash(id), { method: 'DELETE' });
/** POST .../refresh -> 202 {refreshing: true}; 409 while one runs, 429 when too many run. */
export const refreshDashboard = (id) => request(dash(id, '/refresh'), { method: 'POST' });
/** GET .../status -> {refreshing, last_refreshed_at, last_refresh_status, last_refresh_error, snapshot_id}. */
export const dashboardStatus = (id) => request(dash(id, '/status'));

// ---- connectors (owner-scoped; the sign-in itself is a window on GET .../sign-in) ----
/** GET /my/connectors -> {limits: {enabled}, connectors: [Item]}. */
export const listConnectors = () => request('/my/connectors');
/** PUT /my/connectors/{id} {enabled} -> Item; 409 at the limit of 10. */
export const setConnectorEnabled = (id, enabled) =>
  request(`/my/connectors/${encodeURIComponent(id)}`, { method: 'PUT', body: { enabled: enabled === true } });
/** DELETE /my/connectors/{id}/sign-in -> {disconnected: [id]} (every connector of that sign-in). */
export const disconnectConnector = (id) =>
  request(`/my/connectors/${encodeURIComponent(id)}/sign-in`, { method: 'DELETE' });
const confirmation = (cid, id) => `/conversations/${encodeURIComponent(cid)}/confirmations/${encodeURIComponent(id)}`;
/** GET .../confirmations/{id} -> the current Card. */
export const getConfirmation = (cid, id) => request(confirmation(cid, id));
/** POST .../confirmations/{id} {decision, digest} -> the Card (also when the execution failed). */
export const decideConfirmation = (cid, id, decision, digest) =>
  request(confirmation(cid, id), { method: 'POST', body: { decision: decision === 'confirm' ? 'confirm' : 'decline', digest: String(digest ?? '') } });

// ---- team channels (member-scoped: anything else answers 404) ----
const ch = (id, rest = '') => `/channels/${encodeURIComponent(id)}${rest}`;
/** GET /users?q= (3..100 characters) -> [{principal, name, email}], at most 10. */
export const searchUsers = (q) => request(`/users?q=${encodeURIComponent(q)}`);
export const listChannels = () => request('/channels');
export const createChannel = (name) => request('/channels', { method: 'POST', body: { name } });
export const getChannel = (id) => request(ch(id));
export const renameChannel = (id, name) => request(ch(id), { method: 'PATCH', body: { name } });
export const deleteChannel = (id) => request(ch(id), { method: 'DELETE' });
export const addChannelMember = (id, principal) => request(ch(id, '/members'), { method: 'POST', body: { principal } });
export const removeChannelMember = (id, principal) => request(ch(id, `/members/${encodeURIComponent(principal)}`), { method: 'DELETE' });
export const leaveChannel = (id) => request(ch(id, '/leave'), { method: 'POST' });
export const addChannelAgent = (id, name) => request(ch(id, '/agents'), { method: 'POST', body: { name } });
export const removeChannelAgent = (id, name) => request(ch(id, `/agents/${encodeURIComponent(name)}`), { method: 'DELETE' });
/** POST .../invite -> {url}: a new link; the old one stops working. */
export const resetInvite = (id) => request(ch(id, '/invite'), { method: 'POST' });
export const revokeInvite = (id) => request(ch(id, '/invite'), { method: 'DELETE' });
export const joinChannel = (token) => request('/channels/join', { method: 'POST', body: { token } });
/** GET .../messages: without `after` the newest 200 (ascending); `?after=` what came since. */
export const listChannelMessages = (id, after) =>
  request(ch(id, `/messages${Number.isFinite(Number(after)) && Number(after) > 0 ? `?after=${Number(after)}` : ''}`));
/** GET .../messages?before=<position>: the 200 before it (ascending); [] when there are none. */
export const listChannelMessagesBefore = (id, before) => request(ch(id, `/messages?before=${Number(before)}`));
/** POST .../mentions/{mid}/cancel (its requester or the owner) -> the mention (failed, error canceled); 409 when it already ended. */
export const cancelMention = (id, mentionId) =>
  request(ch(id, `/mentions/${encodeURIComponent(mentionId)}/cancel`), { method: 'POST' });
/** POST .../messages, multipart `text` + `files` -> {message, mentions}; does not wait for the agents. */
export function postChannelMessage(id, { text, files = [] }) {
  const form = new FormData();
  form.append('text', text);
  for (const f of files) form.append('files', f, f.name);
  return request(ch(id, '/messages'), { method: 'POST', body: form });
}
export const listMentions = (id) => request(ch(id, '/mentions'));
export const confirmMention = (id, mentionId, run) =>
  request(ch(id, `/mentions/${encodeURIComponent(mentionId)}/confirm`), { method: 'POST', body: { run: run === true } });
export const markChannelRead = (id, position) => request(ch(id, '/read'), { method: 'POST', body: { position } });
/**
 * GET .../stream: the channel's live events until the connection ends (or `signal` aborts).
 * `onOpen()` is called once the subscription is answered, before its first event.
 */
export async function streamChannel(id, { onEvent, onOpen, signal } = {}) {
  const res = await fetchImpl(BASE + ch(id, '/stream'), {
    headers: baseHeaders({ Accept: 'text/event-stream' }),
    credentials: 'same-origin',
    signal,
  });
  if (!res.ok) throw await fail(res);
  onOpen?.();
  await consumeStream(res.body, onEvent);
}

/** The filename of a Content-Disposition header (RFC 5987 form first), or the fallback. */
export function attachmentFilename(header, fallback = 'webchat-bundle.json') {
  const h = String(header || '');
  const star = /filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/.exec(h);
  if (star) { try { return decodeURIComponent(star[1].trim()); } catch { /* fall through */ } }
  const plain = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)/.exec(h);
  const name = plain ? (plain[1] || plain[2] || '') : '';
  return name.replace(/[\\/]/g, '').trim() || fallback;
}

/**
 * GET /my/export as a Blob with the server's filename. `query` comes from
 * `exportQuery` (myagents.js): '' exports everything of the user.
 */
export async function exportBundle(query = '') {
  const res = await fetchImpl(`${BASE}/my/export${query}`, { headers: baseHeaders(), credentials: 'same-origin' });
  if (!res.ok) throw await fail(res);
  return { blob: await res.blob(), filename: attachmentFilename(res.headers.get('content-disposition')) };
}

/** POST /my/import: multipart `file` plus `on_conflict` (rename | replace | skip). */
export function importBundle(file, onConflict = 'rename') {
  const form = new FormData();
  form.append('file', file, file.name || 'bundle.json');
  form.append('on_conflict', onConflict);
  return request('/my/import', { method: 'POST', body: form });
}

export const fileUrl = (id, inline = false) =>
  `${BASE}/files/${encodeURIComponent(id)}${inline ? '?inline=1' : ''}`;

/**
 * GET /files/{id}/preview (addendum f): {kind: sheets|document|text|inline, ...}.
 * A 415 (no preview for the type) or 422 (unreadable) throws ApiError with
 * `status` and `detail`, like every other call.
 */
export const filePreview = (id) => request(`/files/${encodeURIComponent(id)}/preview`);

/**
 * Where a file card points: a channel's file carries `url`
 * (/chat/api/channels/{cid}/files/{fid}: the chat's /files/{id} serves only
 * the uploader); taken only in exactly that form, else the chat's route.
 */
const CHANNEL_FILE = /^\/chat\/api\/channels\/[^/?#]+\/files\/[^/?#]+$/;
export function fileHref(file, inline = false) {
  if (typeof file?.url === 'string' && CHANNEL_FILE.test(file.url)) return `${file.url}${inline ? '?inline=1' : ''}`;
  return fileUrl(file?.id || file?.file_id, inline);
}

/**
 * The preview of a file card's file: a channel's file through its channel's
 * route (GET /channels/{cid}/files/{fid}/preview, member-scoped), any other
 * through the chat's /files/{id}/preview.
 */
export function filePreviewFor(file) {
  if (typeof file?.url === 'string' && CHANNEL_FILE.test(file.url)) return requestUrl(`${file.url}/preview`);
  return filePreview(file?.id || file?.file_id);
}

/** Fetch a file as a Blob (for image thumbnails); `href` the inline URL when not the chat's own. */
export async function fetchFileBlob(id, href = null) {
  const res = await fetchImpl(href || fileUrl(id, true), { headers: baseHeaders(), credentials: 'same-origin' });
  if (!res.ok) throw await fail(res);
  return res.blob();
}

/**
 * Incremental text/event-stream parser. Feed it chunks (strings) in any
 * split; it calls `onEvent({type, data, raw})` for each dispatched event.
 * `data` is the JSON-parsed payload when it parses, else the raw string.
 * Comment lines (`: ping`) are dropped. Call `end()` for a trailing event
 * without a final blank line.
 */
export function createSSEParser(onEvent) {
  let buffer = '';
  let eventType = '';
  let dataLines = [];

  function dispatch() {
    if (!dataLines.length) { eventType = ''; return; }
    const raw = dataLines.join('\n');
    let data = raw;
    try { data = JSON.parse(raw); } catch { /* keep raw */ }
    const type = eventType || 'message';
    eventType = '';
    dataLines = [];
    onEvent({ type, data, raw });
  }

  function handleLine(line) {
    if (line === '') { dispatch(); return; }
    if (line.startsWith(':')) return;
    const colon = line.indexOf(':');
    let field = line;
    let value = '';
    if (colon >= 0) {
      field = line.slice(0, colon);
      value = line.slice(colon + 1);
      if (value.startsWith(' ')) value = value.slice(1);
    }
    if (field === 'event') eventType = value;
    else if (field === 'data') dataLines.push(value);
    // id / retry / unknown fields are ignored
  }

  return {
    push(chunk) {
      buffer += chunk;
      let nl;
      while ((nl = buffer.search(/\r\n|\n|\r/)) >= 0) {
        const sepLen = buffer[nl] === '\r' && buffer[nl + 1] === '\n' ? 2 : 1;
        // A lone CR at the very end could be half of CRLF: wait for more.
        if (buffer[nl] === '\r' && nl === buffer.length - 1) break;
        const line = buffer.slice(0, nl);
        buffer = buffer.slice(nl + sepLen);
        handleLine(line);
      }
    },
    end() {
      if (buffer) { handleLine(buffer); buffer = ''; }
      dispatch();
    },
  };
}

/**
 * POST a user turn and consume the SSE answer. `onEvent` gets every parsed
 * event; resolves when the stream ends (after `done`, or on a cut
 * connection). A non-2xx answer throws ApiError before any event.
 */
export async function sendMessage(conversationId, { text, files = [], model }, { onEvent, signal } = {}) {
  const form = new FormData();
  form.append('text', text);
  for (const f of files) form.append('files', f, f.name);
  if (model) form.append('model', model);
  const res = await fetchImpl(`${BASE}/conversations/${encodeURIComponent(conversationId)}/messages`, {
    method: 'POST',
    body: form,
    headers: baseHeaders({ Accept: 'text/event-stream' }),
    credentials: 'same-origin',
    signal,
  });
  if (!res.ok) throw await fail(res);
  await consumeStream(res.body, onEvent);
}

export async function consumeStream(body, onEvent) {
  const parser = createSSEParser(onEvent);
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    parser.push(decoder.decode(value, { stream: true }));
  }
  parser.push(decoder.decode());
  parser.end();
}
