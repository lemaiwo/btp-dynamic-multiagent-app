// One saved dashboard (#/dashboards/<id>): the header (title, description,
// agent, status chip, when it was refreshed), Refresh, a menu with Edit (the
// hook of the edit dialog, given by the caller) and Delete (behind a
// question), and the widget grid of the newest snapshot (hidden widgets left
// out, `size` 2 spanning the grid). The states: loading; "Not refreshed yet";
// refreshing (the old widgets stay with a note); a failed refresh (a strip
// with the error in words and Retry; a link to Connectors when a sign-in is
// needed); a dashboard that is gone (404) or that this version cannot show
// (422: Delete stays available).
//
// While a refresh runs, its status is read every `pollMs` (2 s) only while
// the page is shown and the idle watch says active (idle.js: visible, input
// in the last 10 minutes); when it ends the dashboard is read ONCE more (a
// refresh moves its `updated_at`: an edit after it starts from that read).
// A poll answered 401 or 403 stops the polling. On open, a stale on_open
// dashboard that is not refreshing, whose agent can refresh it and whose last
// refresh did not fail posts /refresh once per page view.
//
// Focus: Refresh stays the same, focusable button while a refresh runs
// (aria-disabled, aria-busy); when a render removes the element that had the
// focus (Retry, a chart's toggle) the focus goes to Refresh, else to the back
// link. A polite live region says that the refresh runs and how it ended.
// Everything of the server or the data is text.

import * as defaultApi from '../api.js';
import { TEXTS, summaryView, formatValue, shouldRefreshOnOpen } from '../dashboards.js';
import { createIdleWatch, createIdlePoll } from '../idle.js';
import { renderWidgets } from './dashboardWidgets.js';
import { chipEl } from './dashboards.js';
import { onThemeChange } from '../theme.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}
function button(label, className, onClick) {
  const b = el('button', className, label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}
const currentTheme = () => (document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light');
// the refusals whose server text is a fixed text of the contract (403, 429): shown as they are
const FIXED_DETAIL = new Set([403, 429]);

/**
 * createDashboardPage(root, {api, notify, onDeleted, editor, watch, pollMs, now, locale, timeZone})
 * -> {open(id), hide(), data()}
 * `editor` (Task 12): {open(dashboard, {onSaved(fresh)})}; without it there is no Edit.
 * `onDeleted()`: the dashboard was deleted (the caller goes to the list).
 */
export function createDashboardPage(root, {
  api = defaultApi, notify = () => {}, onDeleted = () => {}, editor = null, watch = null, pollMs = 2000,
  now = () => new Date(), locale, timeZone,
} = {}) {
  const st = { id: null, d: null, phase: 'idle', error: null, refreshing: false, starting: false };
  let view = 0;
  let shown = false;
  let polling = false;
  let pollBusyView = -1; // the page view whose poll is in flight
  let grid = null;
  let gridKey = null;
  let watcher = watch;
  let poll = null;
  const pollOf = () => {
    if (!poll) {
      watcher = watcher || createIdleWatch();
      poll = createIdlePoll(() => pollOnce(), pollMs, watcher);
    }
    return poll;
  };

  // ---- the frame (built once, filled by render) ----
  const page = el('div', 'agents-page dashboard-page');
  page.hidden = true;
  const head = el('div', 'page-head dash-page-head');
  const back = el('a', 'back-link', TEXTS.back_list);
  back.href = '#/dashboards';
  const top = el('div', 'dash-page-top');
  const heading = el('div', 'dash-page-heading');
  const titleEl = el('h2', 'page-title dash-page-title');
  const descEl = el('p', 'page-intro dash-page-desc');
  heading.append(titleEl, descEl);
  const actions = el('div', 'dash-page-actions');
  const refreshBtn = button(TEXTS.refresh, 'btn primary dash-refresh', () => refresh());
  refreshBtn.setAttribute('aria-disabled', 'false');
  const menuWrap = el('div', 'dash-menu-wrap');
  const moreBtn = button('⋯', 'btn dash-more', () => (menu.hidden ? openMenu() : closeMenu()));
  moreBtn.setAttribute('aria-label', TEXTS.more);
  moreBtn.setAttribute('title', TEXTS.more);
  moreBtn.setAttribute('aria-haspopup', 'menu');
  moreBtn.setAttribute('aria-expanded', 'false');
  const menu = el('div', 'menu dash-menu');
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', TEXTS.more);
  menu.hidden = true;
  const editItem = editor ? button(TEXTS.edit, 'dash-menu-edit', () => { closeMenu(); openEditor(); }) : null;
  const deleteItem = button(TEXTS.delete, 'danger dash-menu-delete', () => { closeMenu(); askDelete(); });
  for (const item of [editItem, deleteItem]) {
    if (!item) continue;
    item.setAttribute('role', 'menuitem');
    menu.appendChild(item);
  }
  menuWrap.append(moreBtn, menu);
  actions.append(refreshBtn, menuWrap);
  top.append(heading, actions);
  const meta = el('div', 'dash-page-meta');
  const unusable = el('p', 'dash-page-unusable', TEXTS.agent_unusable);
  const live = el('p', 'sr-only dash-page-live');
  live.setAttribute('role', 'status');
  head.append(back, top, meta, unusable, live);
  const body = el('div', 'dash-page-body');
  page.append(head, body);
  root.appendChild(page);

  // ---- the delete question ----
  const confirm = document.createElement('dialog');
  confirm.className = 'confirm dash-delete';
  confirm.setAttribute('aria-labelledby', 'dash-delete-title');
  const cTitle = el('h3', null, TEXTS.delete_question);
  cTitle.id = 'dash-delete-title';
  const cRow = el('div', 'confirm-actions');
  const cCancel = button(TEXTS.cancel, 'btn', () => confirm.close());
  const cOk = button(TEXTS.delete, 'btn danger', () => { confirm.close(); remove(); });
  cRow.append(cCancel, cOk);
  confirm.append(cTitle, el('p', null, TEXTS.delete_text), cRow);
  document.body.appendChild(confirm);

  // ---- the menu ----
  function openMenu() {
    if (editItem) editItem.disabled = st.refreshing || st.starting || !st.d;
    menu.hidden = false;
    moreBtn.setAttribute('aria-expanded', 'true');
    (menu.querySelector('button:not(:disabled)') || deleteItem).focus();
  }
  function closeMenu(refocus = false) {
    if (menu.hidden) return;
    menu.hidden = true;
    moreBtn.setAttribute('aria-expanded', 'false');
    if (refocus) moreBtn.focus();
  }
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !menu.hidden) closeMenu(true); });
  // Tab out of the menu: closed, and the Tab goes on from ⋯ (its default action runs after this)
  menu.addEventListener('keydown', (e) => { if (e.key === 'Tab') closeMenu(true); });
  const closeEditor = () => { if (editor && typeof editor.close === 'function') editor.close(); };
  document.addEventListener('click', (e) => { if (!menu.hidden && !menuWrap.contains(e.target)) closeMenu(); });

  onThemeChange?.((t) => { if (grid && typeof grid.setTheme === 'function') grid.setTheme(t === 'dark' ? 'dark' : 'light'); });

  // ---- data ----
  async function open(id) {
    const v = ++view;
    stopPolling();
    closeMenu();
    closeEditor();
    live.textContent = '';
    st.id = String(id);
    st.d = null;
    st.phase = 'loading';
    st.error = null;
    st.refreshing = false;
    st.starting = false;
    shown = true;
    page.hidden = false;
    render();
    let d;
    try {
      d = await api.getDashboard(st.id);
    } catch (e) {
      if (v !== view) return;
      failLoad(e);
      return;
    }
    if (v !== view) return;
    take(d);
    // on open, once per page view: a stale on_open dashboard that is not refreshing
    if (!st.refreshing && shouldRefreshOnOpen(st.d, now())) refresh();
  }

  function failLoad(e) {
    st.phase = 'error';
    st.error = e?.status === 404 ? 'not_found' : e?.status === 422 ? 'cannot_show' : 'failed';
    st.d = null;
    stopPolling();
    render();
  }

  /** A dashboard read from the server is shown; a running refresh is polled. */
  function take(d) {
    st.d = d && typeof d === 'object' ? d : null;
    if (!st.d) { failLoad(null); return; }
    st.phase = 'ready';
    st.refreshing = st.d.refreshing === true;
    render();
    if (st.refreshing) startPolling(); else stopPolling();
  }

  async function reload() {
    const v = view;
    try {
      const d = await api.getDashboard(st.id);
      if (v !== view) return;
      take(d);
    } catch (e) {
      if (v !== view) return;
      if (e?.status === 404 || e?.status === 422) failLoad(e);
      else render(); // the status read already says how the refresh ended
    }
  }

  function startPolling() {
    if (!shown || polling) return;
    polling = true;
    pollOf().start();
  }
  function stopPolling() {
    polling = false;
    poll?.stop();
  }

  async function pollOnce() {
    const v = view;
    if (!polling || pollBusyView === v || !st.d) return;
    pollBusyView = v;
    let s;
    try {
      s = await api.dashboardStatus(st.id);
    } catch (e) {
      if (v !== view) return;
      if (e?.status === 404) failLoad(e);
      else if (e?.status === 401 || e?.status === 403) stopPolling(); // signed out: the app's banner says so
      return; // anything else: the next beat asks again
    } finally {
      if (pollBusyView === v) pollBusyView = -1;
    }
    if (v !== view || !polling || !st.d || !s || typeof s !== 'object') return;
    if (s.refreshing === true) return;
    // the refresh ended: one read of the dashboard (its stamp and snapshot moved)
    stopPolling();
    st.refreshing = false;
    st.d = { ...st.d, refreshing: false };
    for (const k of ['last_refreshed_at', 'last_refresh_status', 'last_refresh_error']) if (k in s) st.d[k] = s[k];
    await reload();
    if (v !== view || !st.d) return;
    live.textContent = st.d.last_refresh_status === 'failed' ? TEXTS.chip_failed : TEXTS.refresh_done;
  }

  async function refresh() {
    if (!st.d || st.refreshing || st.starting) return;
    const v = view;
    st.starting = true;
    render();
    try {
      await api.refreshDashboard(st.id);
    } catch (e) {
      if (v !== view) return;
      st.starting = false;
      if (e?.status === 409) { markRefreshing(); return; } // one is already running: follow it
      if (e?.status === 404) { failLoad(e); return; }
      if (e?.status !== 401) notify(FIXED_DETAIL.has(e?.status) && typeof e.detail === 'string' ? e.detail : TEXTS.refresh_failed_start, 'error');
      render();
      return;
    }
    if (v !== view) return;
    st.starting = false;
    markRefreshing();
  }

  function markRefreshing() {
    if (!st.d) return;
    st.refreshing = true;
    live.textContent = TEXTS.chip_running;
    st.d = { ...st.d, refreshing: true };
    render();
    startPolling();
  }

  function openEditor() {
    if (!editor || !st.d || st.refreshing || st.starting) return;
    const v = view;
    editor.open(st.d, {
      returnFocus: moreBtn, // the menu item is hidden by then: the focus goes back to ⋯
      onSaved: (fresh) => {
        if (v !== view || !fresh || typeof fresh !== 'object' || String(fresh.id) !== st.id) return;
        take(fresh);
      },
    });
  }

  function askDelete() {
    confirm.showModal();
    cCancel.focus();
  }

  async function remove() {
    const v = view;
    const id = st.id;
    try {
      await api.deleteDashboard(id);
    } catch (e) {
      if (v !== view) return;
      if (e?.status === 404) { stopPolling(); view++; notify(TEXTS.not_found); onDeleted(); return; }
      if (e?.status !== 401) notify(TEXTS.delete_failed, 'error');
      return;
    }
    if (v !== view) return;
    stopPolling();
    view++; // nothing of this dashboard is read again
    notify(TEXTS.deleted);
    onDeleted();
  }

  // ---- rendering ----
  /** Render, and keep the focus on the page when the element that had it is gone. */
  function render() {
    const had = document.activeElement;
    const inPage = had && had !== document.body && page.contains(had);
    draw();
    if (!inPage || (had.isConnected && !had.closest('[hidden]'))) return; // still there and shown
    const target = !top.hidden && !refreshBtn.disabled ? refreshBtn : back;
    target.focus();
  }

  function draw() {
    const ready = st.phase === 'ready' && st.d;
    top.hidden = !ready;
    meta.hidden = !ready;
    unusable.hidden = true;
    if (!ready) {
      titleEl.textContent = '';
      descEl.textContent = '';
      body.replaceChildren(stateBody());
      grid = null;
      gridKey = null;
      return;
    }
    const d = st.d;
    const v = summaryView(d);
    titleEl.textContent = v.title || '–';
    descEl.textContent = v.description;
    descEl.hidden = !v.description;
    const busy = st.refreshing || st.starting;
    // busy: the same button, still focusable (a click is ignored by refresh()); a disabled one would drop the focus
    refreshBtn.disabled = !busy && !v.agentUsable;
    refreshBtn.setAttribute('aria-disabled', String(busy));
    if (busy) refreshBtn.setAttribute('aria-busy', 'true'); else refreshBtn.removeAttribute('aria-busy');
    refreshBtn.textContent = busy ? TEXTS.chip_running : TEXTS.refresh;
    meta.replaceChildren();
    meta.appendChild(el('span', 'dash-page-agent', `${TEXTS.label_agent}: ${v.agentName}`));
    meta.appendChild(chipEl(v.chip));
    if (v.lastRefreshedAt) meta.appendChild(el('span', 'dash-page-when', `${TEXTS.refreshed_at} ${formatValue(v.lastRefreshedAt, 'datetime', locale, timeZone)}`));
    unusable.hidden = v.agentUsable;

    const parts = [];
    if (v.error) parts.push(strip(v));
    const snap = d.snapshot && typeof d.snapshot === 'object' ? d.snapshot : null;
    if (busy && snap) {
      const note = el('p', 'dash-page-note', TEXTS.refreshing_note);
      note.setAttribute('role', 'status');
      parts.push(note);
    }
    if (snap) {
      const key = `${snap.id ?? ''}|${d.revision ?? ''}|${d.updated_at ?? ''}`;
      if (!grid || gridKey !== key) {
        const width = Math.round((body.clientWidth || 0) / 2) || undefined;
        const wrap = el('div', 'dash dash-page-grid');
        wrap.appendChild(renderWidgets(d.layout, snap.data, { theme: currentTheme(), width, locale, timeZone }));
        grid = wrap.firstChild;
        grid._wrap = wrap;
        gridKey = key;
      }
      grid._wrap.classList.toggle('is-refreshing', busy);
      parts.push(grid._wrap);
    } else {
      grid = null;
      gridKey = null;
      const empty = el('div', 'dash-page-empty');
      if (busy) empty.textContent = `${TEXTS.chip_running} ${TEXTS.first_refresh}`;
      else empty.textContent = `${TEXTS.not_refreshed} ${TEXTS.no_data}`;
      if (busy) empty.setAttribute('role', 'status');
      parts.push(empty);
    }
    body.replaceChildren(...parts);
  }

  function strip(v) {
    const s = el('div', 'dash-strip tone-error');
    s.setAttribute('role', 'alert');
    s.appendChild(el('p', 'dash-strip-text', v.error));
    const act = el('div', 'dash-strip-actions');
    if (v.signInNeeded) {
      const a = el('a', 'btn small dash-strip-signin', TEXTS.sign_in_link);
      a.href = '#/connectors';
      act.appendChild(a);
    }
    const retry = button(TEXTS.retry, 'btn small dash-retry', () => refresh());
    retry.disabled = !v.agentUsable;
    act.appendChild(retry);
    s.appendChild(act);
    return s;
  }

  function stateBody() {
    if (st.phase === 'loading') return el('p', 'page-loading', TEXTS.loading);
    const box = el('div', 'dash-page-error');
    if (st.error === 'not_found') {
      const p = el('p', 'page-error', TEXTS.not_found);
      p.setAttribute('role', 'alert');
      box.appendChild(p);
      return box;
    }
    if (st.error === 'cannot_show') {
      const p = el('p', 'page-error', TEXTS.cannot_show);
      p.setAttribute('role', 'alert');
      box.append(p, button(TEXTS.delete, 'btn danger-text dash-delete-btn', () => askDelete()));
      return box;
    }
    const p = el('p', 'page-error', TEXTS.dashboard_failed);
    p.setAttribute('role', 'alert');
    box.append(p, button(TEXTS.try_again, 'btn dash-try-again', () => open(st.id)));
    return box;
  }

  return {
    open,
    hide() {
      shown = false;
      view++;
      stopPolling();
      closeMenu();
      closeEditor(); // a route change closes the edit dialog
      if (confirm.open) confirm.close();
      page.hidden = true;
    },
    data: () => st,
  };
}
