// The two Dashboards routes of the web chat: #/dashboards (the list page) and
// #/dashboards/<id> (one dashboard). app.js asks `matches(hash)`, checks
// /me's `dashboards` switch, shows its page view and calls `open(hash)`;
// `hide()` when another view is shown. The pages live in
// render/dashboards.js and render/dashboardPage.js; Edit opens the edit dialog
// of render/dashboardEdit.js (or the `editor` given).

import { createDashboardsList } from './render/dashboards.js';
import { createDashboardPage } from './render/dashboardPage.js';
import { createDashboardEdit } from './render/dashboardEdit.js';

const HASH_RE = /^#\/dashboards(?:\/([^/?#]*))?(?:[/?#].*)?$/;

/** {id: null} for the list, {id} for a dashboard, null for any other hash. */
export function parseDashboardsHash(hash) {
  const m = HASH_RE.exec(typeof hash === 'string' ? hash : '');
  if (!m) return null;
  if (!m[1]) return { id: null };
  try { return { id: decodeURIComponent(m[1]) }; } catch { return { id: null }; }
}

export const dashboardHash = (id) => (id == null ? '#/dashboards' : `#/dashboards/${encodeURIComponent(id)}`);

/**
 * createDashboardsRoute(root, {notify, api, watch, editor, locale, timeZone})
 * -> {matches(hash), open(hash), hide()}
 */
export function createDashboardsRoute(root, { notify, api, watch, editor, pollMs, locale, timeZone } = {}) {
  const opts = { notify, locale, timeZone, ...(api ? { api } : {}) };
  const list = createDashboardsList(root, opts);
  const page = createDashboardPage(root, {
    ...opts, watch, editor: editor || createDashboardEdit({ api: api || undefined, notify }), ...(pollMs ? { pollMs } : {}),
    onDeleted: () => { if (typeof location !== 'undefined') location.hash = dashboardHash(null); },
  });
  return {
    matches: (hash) => parseDashboardsHash(hash) !== null,
    open(hash) {
      const r = parseDashboardsHash(hash) || { id: null };
      if (r.id) { list.hide(); return page.open(r.id); }
      page.hide();
      return list.show();
    },
    hide() { list.hide(); page.hide(); },
  };
}
