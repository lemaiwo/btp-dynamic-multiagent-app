// The Dashboards pages of the web chat suite: the list page
// (render/dashboards.js), the dashboard page (render/dashboardPage.js), the
// route module (dashboardsRoute.js), the sidebar link and the app.js hook.
// Run by tests/webchat_dashboards_ui.mjs, under the jsdom window that
// tests/test_webchat_ui.mjs owns. The pages take a fake `api` and a fake idle
// watch, so polling is driven by the test.

import { readFileSync } from 'node:fs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const EVIL = '<img src=x onerror="globalThis.__pwned=1"><b>bold</b>';

function apiError(status, detail) {
  return Object.assign(new Error(detail || 'x'), { status, detail });
}

/** A fake api whose answers the test changes as it goes; every call is recorded. */
function fakeApi(answers) {
  const calls = [];
  const call = (name, ...args) => {
    calls.push([name, ...args]);
    const a = answers[name];
    const out = typeof a === 'function' ? a(...args) : a;
    return out instanceof Error ? Promise.reject(out) : Promise.resolve(structuredClone(out ?? null));
  };
  return {
    calls,
    count: (name) => calls.filter((c) => c[0] === name).length,
    listDashboards: () => call('list'),
    getDashboard: (id) => call('get', id),
    refreshDashboard: (id) => call('refresh', id),
    dashboardStatus: (id) => call('status', id),
    deleteDashboard: (id) => call('delete', id),
    patchDashboard: (id, body) => call('patch', id, body),
  };
}

/** The idle watch of idle.js, driven by hand. */
function fakeWatch() {
  let on = true;
  const wakes = new Set();
  return {
    active: () => on,
    onWake(fn) { wakes.add(fn); return () => wakes.delete(fn); },
    onIdle() { return () => {}; },
    sleep() { on = false; },
    wake() { on = true; for (const fn of [...wakes]) fn(); },
  };
}

const LAYOUT = {
  version: 2, title: 'Team workload', widgets: [
    { id: 'k', type: 'kpi', title: 'Open items', value: 'totals.open', format: 'number', size: 1, hidden: false },
    { id: 't', type: 'text', title: 'Wide text', text: 'line', size: 2, hidden: false },
    { id: 'h', type: 'text', title: 'Hidden one', text: 'not shown', size: 1, hidden: true },
  ],
};

function dashboard(over = {}) {
  return {
    id: 'd1', title: 'Team workload', description: 'Open items per person',
    agent: { ref: 'admin:planner', name: 'planner', usable: true },
    refresh_mode: 'manual', refreshing: false,
    last_refreshed_at: '2026-12-24T08:00:00Z', last_refresh_status: 'ok', last_refresh_error: null,
    updated_at: '2026-12-24T08:00:00Z', access: 'basic', refresh_prompt: 'Show the workload', layout: LAYOUT,
    revision: 1, stale_after_minutes: 60, stale: false, created_at: '2026-12-20T08:00:00Z',
    snapshot: { id: 's1', created_at: '2026-12-24T08:00:00Z', data: { totals: { open: 31 } } },
    ...over,
  };
}

function summary(over = {}) {
  const d = dashboard(over);
  return { id: d.id, title: d.title, description: d.description, agent: d.agent, refresh_mode: d.refresh_mode, refreshing: d.refreshing,
    last_refreshed_at: d.last_refreshed_at, last_refresh_status: d.last_refresh_status, last_refresh_error: d.last_refresh_error, updated_at: d.updated_at };
}

const noMarkup = (root) => !root.querySelector('img, b, script') && globalThis.__pwned === undefined;

export async function runDashboardPageSections({ check, eq }) {
  const DLG = window.HTMLDialogElement.prototype;
  if (!DLG.showModal) { DLG.showModal = function () { this.open = true; }; DLG.close = function () { this.open = false; this.dispatchEvent(new window.Event('close')); }; }
  const D = await import('../static/chat/dashboards.js');
  const L = await import('../static/chat/render/dashboards.js');
  const P = await import('../static/chat/render/dashboardPage.js');
  const R = await import('../static/chat/dashboardsRoute.js');
  const mount = () => { const r = document.createElement('div'); document.body.appendChild(r); return r; };
  const OPTS = { locale: 'en-US', timeZone: 'UTC' };

  console.log('\n== dashboards: the list page ==');
  {
    const root = mount();
    const api = fakeApi({ list: [
      summary(),
      summary({ id: 'd/2', title: EVIL, description: EVIL, agent: { ref: 'mine:9', name: null, usable: false }, last_refresh_status: 'failed', last_refresh_error: 'sign_in_needed' }),
      summary({ id: 'd3', title: 'Running', refreshing: true, last_refresh_status: 'never', last_refreshed_at: null }),
    ] });
    const page = L.createDashboardsList(root, { api, notify: () => {}, ...OPTS });
    await page.show();
    const rows = [...root.querySelectorAll('li.dash-row')];
    check('list: one row per dashboard, in the order of the answer', rows.length === 3);
    const link = (r) => r.querySelector('a.dash-row-title');
    check('list: the title links to the dashboard (id encoded)', link(rows[0]).getAttribute('href') === '#/dashboards/d1' && link(rows[1]).getAttribute('href') === '#/dashboards/d%2F2');
    check('list: title and description are text', link(rows[1]).textContent === EVIL && rows[1].querySelector('.row-desc').textContent === EVIL && noMarkup(root));
    const chip = (r) => r.querySelector('.dash-status');
    check('list: the status chips with their tone', chip(rows[0]).textContent === 'Up to date' && chip(rows[0]).classList.contains('tone-ok')
      && chip(rows[1]).textContent === 'Refresh failed' && chip(rows[1]).classList.contains('tone-error')
      && chip(rows[2]).textContent === 'Refreshing…' && chip(rows[2]).classList.contains('tone-running'));
    check('list: the agent of a row', rows[0].querySelector('.dash-row-agent').textContent === 'planner');
    check('list: agent.usable false is shown as "Agent no longer available"', rows[1].querySelector('.dash-row-unusable')?.textContent === 'Agent no longer available'
      && !rows[0].querySelector('.dash-row-unusable'));
    check('list: a failed refresh is worded; sign_in_needed links to Connectors',
      rows[1].querySelector('.dash-row-error').textContent === D.ERROR_TEXTS.sign_in_needed && rows[1].querySelector('a[href="#/connectors"]')
      && !rows[0].querySelector('.dash-row-error'));
    check('list: the list is read once per show, never polled', api.count('list') === 1);
    await tick(60);
    check('list: still one read after a while (a refreshing row does not poll)', api.count('list') === 1);
    page.hide();
    check('list: hide hides the page', root.querySelector('.dashboards-page').hidden === true);
    root.remove();
  }
  {
    const root = mount();
    const api = fakeApi({ list: [] });
    const page = L.createDashboardsList(root, { api, notify: () => {}, ...OPTS });
    await page.show();
    check('list: the empty state of the brief', root.querySelector('.empty-list')?.textContent.includes('Ask an agent for a dashboard in a chat, then use Save as dashboard in the viewer.'));
    root.remove();
  }
  {
    const root = mount();
    let fail = true;
    const api = fakeApi({ list: () => (fail ? apiError(500, 'boom') : []) });
    const page = L.createDashboardsList(root, { api, notify: () => {}, ...OPTS });
    const shown = page.show();
    check('list: loading first', root.querySelector('.page-loading')?.textContent === 'Loading…');
    await shown;
    const err = root.querySelector('.page-error');
    check('list: a failed read is a fixed text (never the server detail) with Try again', err?.textContent === D.TEXTS.load_failed && !root.textContent.includes('boom'));
    fail = false;
    root.querySelector('.dashboards-page .page-error + button').click();
    await tick();
    check('list: Try again reads again', api.count('list') === 2 && root.querySelector('.empty-list'));
    root.remove();
  }

  {
    const root = mount();
    const api = fakeApi({ list: apiError(401, 'Unauthorized') });
    const page = L.createDashboardsList(root, { api, notify: () => {}, ...OPTS });
    await page.show();
    check('list: a 401 does not leave "Loading…": a fixed text (the app shows its session banner)', !root.querySelector('.page-loading')
      && root.querySelector('.page-error')?.textContent === D.TEXTS.session_expired && !root.textContent.includes('Unauthorized'));
    root.remove();
  }

  console.log('\n== dashboards: the dashboard page, its states ==');
  const openPage = async (answers, extra = {}) => {
    const root = mount();
    const api = fakeApi(answers);
    const watch = fakeWatch();
    const notes = [];
    const deleted = [];
    const page = P.createDashboardPage(root, { api, notify: (t, k) => notes.push([t, k]), onDeleted: () => deleted.push(1), watch, pollMs: 15, ...OPTS, ...extra });
    return { root, api, watch, notes, deleted, page };
  };
  {
    let resolveGet;
    const t = await openPage({ get: () => new Promise((r) => { resolveGet = r; }) });
    // a pending answer: the fake returns a promise of a promise
    t.api.getDashboard = (id) => { t.api.calls.push(['get', id]); return new Promise((r) => { resolveGet = r; }); };
    const opened = t.page.open('d1');
    check('page: loading first', t.root.querySelector('.page-loading')?.textContent === 'Loading…');
    resolveGet(dashboard());
    await opened;
    await tick();
    const r = t.root;
    check('page: the title and the description as text', r.querySelector('.dash-page-title').textContent === 'Team workload' && r.querySelector('.dash-page-desc').textContent === 'Open items per person');
    check('page: the chip of a refreshed dashboard', r.querySelector('.dash-page-head .dash-status').textContent === 'Up to date');
    check('page: the agent', r.querySelector('.dash-page-agent').textContent.includes('planner'));
    const titles = [...r.querySelectorAll('.dash-card-title')].map((n) => n.textContent);
    check('page: the widgets that are not hidden, in layout order', eq(titles, ['Open items', 'Wide text']));
    check('page: size 2 spans the grid', r.querySelectorAll('.dash-card')[1].classList.contains('size-2') && !r.querySelectorAll('.dash-card')[0].classList.contains('size-2'));
    check('page: Refresh is enabled; no strip', !r.querySelector('.dash-refresh').disabled && !r.querySelector('.dash-strip'));
    check('page: the back link goes to the list', r.querySelector('a.back-link').getAttribute('href') === '#/dashboards');
    check('page: no Edit without the Task 12 hook', !r.querySelector('.dash-menu-edit'));
    check('page: a manual dashboard posts no refresh on open', t.api.count('refresh') === 0);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ snapshot: null, last_refresh_status: 'never', last_refreshed_at: null }) });
    await t.page.open('d1');
    check('page: never refreshed: "Not refreshed yet" and the Never chip', t.root.querySelector('.dash-page-empty')?.textContent.startsWith('Not refreshed yet')
      && t.root.querySelector('.dash-page-head .dash-status').textContent === 'Never refreshed' && !t.root.querySelector('.dash-grid'));
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ refreshing: true }), status: { refreshing: true } });
    await t.page.open('d1');
    const r = t.root;
    check('page: refreshing with old data: the old widgets stay, a note says they are from the last refresh',
      r.querySelector('.dash-grid') && r.querySelector('.dash-page-note')?.textContent.startsWith('Refreshing…') && r.querySelector('.dash-page-note').getAttribute('role') === 'status');
    check('page: refreshing: the chip; Refresh says so and is aria-disabled and busy (not disabled: it keeps the focus)', r.querySelector('.dash-page-head .dash-status').textContent === 'Refreshing…'
      && !r.querySelector('.dash-refresh').disabled && r.querySelector('.dash-refresh').getAttribute('aria-disabled') === 'true'
      && r.querySelector('.dash-refresh').getAttribute('aria-busy') === 'true' && r.querySelector('.dash-refresh').textContent === 'Refreshing…');
    r.querySelector('.dash-refresh').click();
    await tick();
    check('page: a click on the busy Refresh posts nothing', t.api.count('refresh') === 0);
    await tick(60);
    check('page: a dashboard that is refreshing when it opens is polled', t.api.count('status') >= 2);
    t.page.hide();
    const n = t.api.count('status');
    await tick(60);
    check('page: hide stops the polling', t.api.count('status') === n);
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ last_refresh_status: 'failed', last_refresh_error: 'timeout' }), refresh: { refreshing: true }, status: { refreshing: true } });
    await t.page.open('d1');
    const strip = t.root.querySelector('.dash-strip');
    check('page: failed: a strip with the error text and Retry', strip?.getAttribute('role') === 'alert' && strip.querySelector('.dash-strip-text').textContent === D.ERROR_TEXTS.timeout
      && strip.querySelector('button.dash-retry') && !strip.querySelector('a[href="#/connectors"]'));
    check('page: failed with old data: the widgets stay', t.root.querySelector('.dash-grid'));
    strip.querySelector('button.dash-retry').focus();
    strip.querySelector('button.dash-retry').click();
    await tick();
    check('page: Retry removes the strip; the focus goes to Refresh, not to the page body', document.activeElement === t.root.querySelector('.dash-refresh'));
    check('page: Retry posts a refresh', t.api.count('refresh') === 1 && t.root.querySelector('.dash-page-head .dash-status').textContent === 'Refreshing…' && !t.root.querySelector('.dash-strip'));
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ last_refresh_status: 'failed', last_refresh_error: 'sign_in_needed' }) });
    await t.page.open('d1');
    const a = t.root.querySelector('.dash-strip a');
    check('page: sign_in_needed: a link to Connectors', a?.getAttribute('href') === '#/connectors' && a.textContent === D.TEXTS.sign_in_link
      && t.root.querySelector('.dash-strip-text').textContent === D.ERROR_TEXTS.sign_in_needed);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ agent: { ref: 'mine:9', name: null, usable: false }, last_refresh_status: 'failed', last_refresh_error: 'agent_unavailable' }) });
    await t.page.open('d1');
    check('page: an agent that is no longer usable: the notice, Refresh and Retry disabled', t.root.querySelector('.dash-page-unusable')?.textContent === D.TEXTS.agent_unusable
      && t.root.querySelector('.dash-refresh').disabled && t.root.querySelector('.dash-retry').disabled);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ title: EVIL, description: EVIL, agent: { ref: 'admin:x', name: EVIL, usable: true }, last_refresh_status: 'failed', last_refresh_error: EVIL }) });
    await t.page.open('d1');
    check('page: markup in a title, a description, an agent name or an error code stays text', noMarkup(t.root)
      && t.root.querySelector('.dash-strip-text').textContent === D.ERROR_TEXTS.run_failed);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: apiError(404, 'No such dashboard') });
    await t.page.open('nope');
    check('page: 404: "No such dashboard", a link back, no Delete', t.root.querySelector('.page-error')?.textContent === 'No such dashboard' && !t.root.querySelector('.dash-delete-btn'));
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: apiError(500, 'internal detail'), delete: null });
    await t.page.open('d1');
    check('page: another failure: a fixed text with Try again', t.root.querySelector('.page-error')?.textContent === D.TEXTS.dashboard_failed && !t.root.textContent.includes('internal detail')
      && t.root.querySelector('.dash-try-again'));
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: apiError(422, 'This dashboard cannot be shown in this version.'), delete: null });
    await t.page.open('d1');
    check('page: 422: "This dashboard cannot be shown in this version." with Delete still available',
      t.root.querySelector('.page-error')?.textContent === 'This dashboard cannot be shown in this version.' && t.root.querySelector('.dash-delete-btn'));
    t.root.querySelector('.dash-delete-btn').click();
    const dlg = [...document.querySelectorAll('dialog.dash-delete')].pop(); // this page's (every page made one)
    check('page: 422: Delete asks first', dlg?.open === true && t.api.count('delete') === 0);
    dlg.querySelector('.btn.danger').click();
    await tick();
    check('page: 422: Delete deletes and goes to the list', t.api.count('delete') === 1 && t.deleted.length === 1);
    t.page.hide();
    t.root.remove();
  }

  console.log('\n== dashboards: refresh and polling ==');
  {
    let polls = 0;
    const t = await openPage({
      get: () => (t.api.count('status') ? dashboard({ snapshot: { id: 's2', created_at: '2026-12-27T09:00:00Z', data: { totals: { open: 29 } } }, updated_at: '2026-12-27T09:00:00Z' }) : dashboard()),
      refresh: { refreshing: true },
      status: () => { polls += 1; return { refreshing: polls < 3, last_refresh_status: 'ok' }; },
    });
    await t.page.open('d1');
    const live = t.root.querySelector('.dash-page-live');
    check('page: a polite live region for the outcome of a refresh', live?.getAttribute('role') === 'status' && live.textContent === '');
    t.root.querySelector('.dash-refresh').focus();
    t.root.querySelector('.dash-refresh').click();
    await tick(5);
    check('page: the focus stays on Refresh while it runs', document.activeElement === t.root.querySelector('.dash-refresh'));
    check('page: the live region says the refresh runs', live.textContent === 'Refreshing…');
    check('page: Refresh posts once; the chip says Refreshing…', t.api.count('refresh') === 1 && t.root.querySelector('.dash-page-head .dash-status').textContent === 'Refreshing…');
    await tick(150);
    check('page: polled until the refresh ended, then ONE read of the dashboard', polls === 3 && t.api.count('get') === 2);
    check('page: the live region says the refresh finished', live.textContent === D.TEXTS.refresh_done);
    check('page: the focus is still on Refresh, now enabled', document.activeElement === t.root.querySelector('.dash-refresh') && t.root.querySelector('.dash-refresh').getAttribute('aria-disabled') !== 'true');
    check('page: the new data is shown, the chip is Up to date', t.root.querySelector('.dash-kpi-value, .kpi-value, .dash-card')?.textContent.includes('29')
      && t.root.querySelector('.dash-page-head .dash-status').textContent === 'Up to date');
    await tick(80);
    check('page: polling stops after the end', polls === 3 && t.api.count('get') === 2);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ refreshing: true }), status: { refreshing: true } });
    await t.page.open('d1');
    await tick(40);
    t.watch.sleep();
    await tick(30);
    const n = t.api.count('status');
    await tick(80);
    check('page: polling stops while the page is idle or hidden', t.api.count('status') === n && n >= 1);
    t.watch.wake();
    await tick(5);
    check('page: a wake polls at once and starts again', t.api.count('status') === n + 1);
    await tick(60);
    check('page: ... and keeps polling', t.api.count('status') > n + 1);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard(), refresh: apiError(409, 'A refresh is already running'), status: { refreshing: true } });
    await t.page.open('d1');
    t.root.querySelector('.dash-refresh').click();
    await tick(60);
    check('page: 409 on Refresh: the page shows the running refresh and polls', t.api.count('status') >= 1 && t.root.querySelector('.dash-page-head .dash-status').textContent === 'Refreshing…');
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard(), refresh: apiError(429, 'Too many refreshes are running: try again in a moment') });
    await t.page.open('d1');
    t.root.querySelector('.dash-refresh').click();
    await tick();
    check('page: 429 on Refresh: the server text as a notice; nothing polls', t.notes.some(([x]) => x === 'Too many refreshes are running: try again in a moment')
      && t.api.count('status') === 0 && !t.root.querySelector('.dash-refresh').disabled);
    t.page.hide();
    t.root.remove();
  }

  {
    const t = await openPage({ get: dashboard({ refreshing: true }), status: apiError(401, 'Unauthorized') });
    await t.page.open('d1');
    await tick(60);
    const n = t.api.count('status');
    await tick(80);
    check('page: a poll answered 401 stops the polling', n === 1 && t.api.count('status') === 1, String(t.api.count('status')));
    t.page.hide();
    t.root.remove();
  }
  {
    // a poll in flight when the page view changes must not block the next view's polling
    let release;
    let first = true;
    const t = await openPage({ get: dashboard({ refreshing: true }), status: { refreshing: true } });
    const orig = t.api.dashboardStatus;
    t.api.dashboardStatus = (id) => {
      if (first) { first = false; t.api.calls.push(['status', id]); return new Promise((r) => { release = r; }); }
      return orig(id);
    };
    await t.page.open('d1');
    await tick(30);
    await t.page.open('d1'); // a new page view while the first poll hangs
    await tick(60);
    check('page: the busy flag of a poll belongs to its page view', t.api.count('status') >= 3, String(t.api.count('status')));
    release?.({ refreshing: true });
    t.page.hide();
    t.root.remove();
  }

  console.log('\n== dashboards: the on-open refresh ==');
  {
    const stale = dashboard({ refresh_mode: 'on_open', stale: true, snapshot: { id: 's1', created_at: '2026-12-01T08:00:00Z', data: { totals: { open: 1 } } } });
    const t = await openPage({ get: stale, refresh: { refreshing: true }, status: { refreshing: false, last_refresh_status: 'failed', last_refresh_error: 'run_failed' } });
    await t.page.open('d1');
    await tick(100);
    check('page: a stale on_open dashboard posts /refresh once on open', t.api.count('refresh') === 1);
    check('page: after that refresh ended (still stale), it does not post again in this page view', t.api.count('refresh') === 1 && t.api.count('get') >= 2);
    t.page.hide();
    await t.page.open('d1');
    await tick(40);
    check('page: a new page view posts again', t.api.count('refresh') === 2);
    t.page.hide();
    t.root.remove();
  }
  {
    const failed = dashboard({ refresh_mode: 'on_open', stale: true, last_refresh_status: 'failed', last_refresh_error: 'invalid_data',
      snapshot: { id: 's1', created_at: '2026-12-01T08:00:00Z', data: { totals: { open: 1 } } } });
    const t = await openPage({ get: failed, refresh: { refreshing: true }, status: { refreshing: true } });
    await t.page.open('d1');
    await tick(30);
    t.page.hide();
    await t.page.open('d1');
    await tick(30);
    check('page: a stale on_open dashboard whose last refresh failed is opened twice: no POST (Retry is by hand)', t.api.count('refresh') === 0 && t.api.count('get') === 2);
    t.root.querySelector('.dash-retry').click();
    await tick();
    check('page: ... and Retry still refreshes it', t.api.count('refresh') === 1);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ refresh_mode: 'on_open', stale: true, snapshot: null, last_refresh_status: 'never', agent: { ref: 'mine:9', name: null, usable: false } }) });
    await t.page.open('d1');
    await tick(30);
    check('page: an on_open dashboard whose agent cannot refresh it posts nothing', t.api.count('refresh') === 0);
    t.page.hide();
    t.root.remove();
  }
  {
    const t = await openPage({ get: dashboard({ refresh_mode: 'on_open', stale: true, snapshot: null, refreshing: true }), status: { refreshing: true } });
    await t.page.open('d1');
    await tick(20);
    check('page: not while a refresh already runs', t.api.count('refresh') === 0);
    t.page.hide();
    t.root.remove();
  }

  console.log('\n== dashboards: the menu, Edit and Delete ==');
  {
    const edits = [];
    const editor = { open: (d, { onSaved }) => edits.push([d, onSaved]) };
    const t = await openPage({ get: dashboard(), delete: null, refresh: { refreshing: true }, status: { refreshing: true } }, { editor });
    await t.page.open('d1');
    const more = t.root.querySelector('.dash-more');
    const menu = t.root.querySelector('.dash-menu');
    check('page: the menu is closed', menu.hidden && more.getAttribute('aria-expanded') === 'false');
    more.click();
    check('page: the menu opens with Edit and Delete', !menu.hidden && more.getAttribute('aria-expanded') === 'true'
      && eq([...menu.querySelectorAll('[role="menuitem"]')].map((b) => b.textContent), ['Edit', 'Delete']));
    menu.querySelector('.dash-menu-edit').click();
    check('page: Edit hands the dashboard shown to the editor hook and closes the menu', edits.length === 1 && edits[0][0].id === 'd1' && edits[0][0].updated_at === '2026-12-24T08:00:00Z' && menu.hidden);
    edits[0][1](dashboard({ title: 'Renamed', updated_at: '2026-12-27T10:00:00Z' }));
    await tick();
    check('page: what the editor saved is shown', t.root.querySelector('.dash-page-title').textContent === 'Renamed');
    more.click();
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' }));
    check('page: Escape closes the menu; the focus is back on ⋯', menu.hidden && document.activeElement === more);
    more.click();
    const item = menu.querySelector('.dash-menu-delete');
    item.focus();
    item.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Tab', bubbles: true }));
    check('page: Tab out of the menu closes it, from ⋯ (the Tab goes on from there)', menu.hidden && document.activeElement === more && more.getAttribute('aria-expanded') === 'false');
    t.root.querySelector('.dash-refresh').click();
    await tick();
    more.click();
    check('page: Edit is disabled while a refresh runs (the stamp moves when it ends)', menu.querySelector('.dash-menu-edit').disabled);
    menu.querySelector('.dash-menu-delete').click();
    const dlg = [...document.querySelectorAll('dialog.dash-delete')].pop(); // this page's (every page made one)
    check('page: Delete asks first, with the fixed question', dlg.open && dlg.querySelector('h3').textContent === D.TEXTS.delete_question && t.api.count('delete') === 0);
    dlg.querySelector('.btn:not(.danger)').click();
    check('page: Cancel deletes nothing', !dlg.open && t.api.count('delete') === 0);
    menu.querySelector('.dash-menu-delete').click();
    dlg.querySelector('.btn.danger').click();
    await tick();
    check('page: Delete deletes, says so and goes to the list', t.api.count('delete') === 1 && t.deleted.length === 1 && t.notes.some(([x]) => x === D.TEXTS.deleted));
    const n = t.api.count('status');
    await tick(50);
    check('page: a deleted dashboard is no longer polled', t.api.count('status') === n);
    t.page.hide();
    t.root.remove();
  }
  {
    let closed = 0;
    const editor = { open: () => {}, close: () => { closed += 1; } };
    const t = await openPage({ get: dashboard() }, { editor });
    await t.page.open('d1');
    const before = closed;
    t.page.hide();
    check('page: hide closes the edit dialog (a route change)', closed === before + 1);
    await t.page.open('d1');
    check('page: opening another page view closes it too', closed >= before + 2);
    t.page.hide();
    t.root.remove();
  }

  console.log('\n== dashboards: the route module ==');
  {
    check('parseDashboardsHash: the list', eq(R.parseDashboardsHash('#/dashboards'), { id: null }) && eq(R.parseDashboardsHash('#/dashboards/'), { id: null }));
    check('parseDashboardsHash: a dashboard (decoded)', eq(R.parseDashboardsHash('#/dashboards/d%2F1'), { id: 'd/1' }) && eq(R.parseDashboardsHash('#/dashboards/abc?x=1'), { id: 'abc' }));
    check('parseDashboardsHash: other hashes are not ours', R.parseDashboardsHash('#/dashboardsx') === null && R.parseDashboardsHash('#/memory') === null && R.parseDashboardsHash('') === null);
    check('parseDashboardsHash: an id that cannot be decoded is the list', eq(R.parseDashboardsHash('#/dashboards/%E0%A4%A'), { id: null }));
    const root = mount();
    const api = fakeApi({ list: [summary()], get: dashboard() });
    const route = R.createDashboardsRoute(root, { api, notify: () => {}, watch: fakeWatch(), ...OPTS });
    await route.open('#/dashboards');
    check('route: #/dashboards shows the list', !root.querySelector('.dashboards-page').hidden && root.querySelector('.dashboard-page').hidden);
    await route.open('#/dashboards/d1');
    check('route: #/dashboards/<id> shows the page', root.querySelector('.dashboards-page').hidden && !root.querySelector('.dashboard-page').hidden && api.count('get') === 1);
    route.hide();
    check('route: hide hides both', root.querySelector('.dashboards-page').hidden && root.querySelector('.dashboard-page').hidden);
    root.remove();
  }

  console.log('\n== dashboards: the sidebar link and the app hook ==');
  {
    const { createSidebar } = await import('../static/chat/render/sidebar.js');
    const sbRoot = document.createElement('nav');
    document.body.appendChild(sbRoot);
    const hits = [];
    const sb = createSidebar(sbRoot, { onDashboards: () => hits.push('dashboards') });
    const base = { conversations: [], query: '', currentId: null, principal: 'p', view: 'chat' };
    const link = () => sbRoot.querySelector('a.sb-link.sb-dashboards');
    sb.render({ ...base, dashboards: false });
    check('sidebar: Dashboards hidden with dashboards: false', link() && link().hidden && link().getAttribute('href') === '#/dashboards');
    sb.render({ ...base, dashboards: true, view: 'dashboards' });
    check('sidebar: Dashboards shown, current on the page', !link().hidden && link().textContent === 'Dashboards' && link().getAttribute('aria-current') === 'page');
    link().click();
    check('sidebar: Dashboards calls onDashboards', eq(hits, ['dashboards']));
    sbRoot.remove();
    const app = readFileSync(new URL('../static/chat/app.js', import.meta.url), 'utf8');
    const lines = app.split('\n').length - (app.endsWith('\n') ? 1 : 0);
    check('app.js imports the route module and stays at or under 951 lines', app.includes("from './dashboardsRoute.js'") && lines <= 951, String(lines));
    check('app.js guards the route with /me dashboards', /me\?\.dashboards === true/.test(app));
  }
}
