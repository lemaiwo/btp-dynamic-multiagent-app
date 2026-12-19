// All HTTP of the inbox page, through the web chat's one helper (requestUrl):
// every call sends X-Requested-With, a 401 calls the unauthorized handler,
// a refusal throws ApiError with `status` and the server's `detail`.

import { requestUrl } from '../chat/api.js';

export { ApiError, setUnauthorizedHandler } from '../chat/api.js';

export const BASE = '/inbox/api';
const req = (path, opts) => requestUrl(BASE + path, opts);

/** GET /items?status=waiting|decided|all: newest first, at most 200, no text. */
export const listItems = (status = 'waiting') => req(`/items?status=${encodeURIComponent(status)}`);
/** GET /items/{id}: the item with text, question, note and answer. */
export const getItem = (id) => req(`/items/${encodeURIComponent(id)}`);
/** POST /items/{id}/decision {decision, note?, answer?}: answers the item. */
export const decide = (id, body) => req(`/items/${encodeURIComponent(id)}/decision`, { method: 'POST', body });
/** GET /count -> {waiting: n}. */
export const getCount = () => req('/count');
/** GET /me -> {principal, admin}. */
export const getMe = () => req('/me');
