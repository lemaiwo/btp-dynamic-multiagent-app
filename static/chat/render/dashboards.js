// The Dashboards list page (#/dashboards): the user's saved dashboards, newest
// change first. A row shows the title (a link to #/dashboards/<id>), the
// description, the agent (with "Agent no longer available" when it can no
// longer refresh), the status chip, when it was last refreshed and, after a
// failed refresh, the error in words (a link to Connectors when a sign-in is
// needed). The list is read when the page is shown; it is not polled (the
// dashboard page polls its own refresh). Everything of the server is text.

import * as defaultApi from '../api.js';
import { TEXTS, summaryView, formatValue } from '../dashboards.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

/** The status chip of a row or a page: a span with the chip's tone as a class. */
export function chipEl(chip) {
  const c = el('span', `dash-status tone-${chip.tone}`, chip.text);
  if (chip.tone === 'running') c.setAttribute('aria-live', 'polite');
  return c;
}

/**
 * createDashboardsList(root, {api, notify, locale, timeZone})
 * -> {show(), hide(), load(), data()}
 */
export function createDashboardsList(root, { api = defaultApi, notify = () => {}, locale, timeZone } = {}) {
  const data = { dashboards: [], loaded: false, error: null };
  let seq = 0;

  const page = el('div', 'agents-page dashboards-page');
  page.hidden = true;
  const head = el('div', 'page-head');
  const back = el('a', 'back-link', TEXTS.back_chat);
  back.href = '#/';
  head.append(back, el('h2', 'page-title', TEXTS.page_title), el('p', 'page-intro', TEXTS.page_intro));
  const panel = el('div', 'dash-list-panel');
  page.append(head, panel);
  root.appendChild(page);

  async function load() {
    const mine = ++seq;
    try {
      const list = await api.listDashboards();
      if (mine !== seq) return;
      data.dashboards = Array.isArray(list) ? list.filter((d) => d && typeof d === 'object') : [];
      data.loaded = true;
      data.error = null;
    } catch (e) {
      if (mine !== seq) return;
      // signed out: the app shows its session banner; the list says so instead of "Loading…"
      data.error = e?.status === 401 ? TEXTS.session_expired : TEXTS.load_failed;
    }
    render();
  }

  function render() {
    panel.replaceChildren();
    if (data.error) {
      const p = el('p', 'page-error', data.error);
      p.setAttribute('role', 'alert');
      const again = el('button', 'btn', TEXTS.try_again);
      again.type = 'button';
      again.addEventListener('click', () => { data.error = null; render(); load(); });
      panel.append(p, again);
      return;
    }
    if (!data.loaded) { panel.appendChild(el('p', 'page-loading', TEXTS.loading)); return; }
    if (!data.dashboards.length) {
      const empty = el('div', 'empty-list');
      empty.append(el('p', 'empty-title', TEXTS.empty_list_title), el('p', 'empty-sub', TEXTS.empty_list));
      panel.appendChild(empty);
      return;
    }
    const ul = el('ul', 'rows dash-rows');
    for (const d of data.dashboards) ul.appendChild(row(summaryView(d)));
    panel.appendChild(ul);
  }

  function row(v) {
    const li = el('li', 'row dash-row');
    const main = el('div', 'row-main');
    const title = el('a', 'dash-row-title', v.title || '–');
    title.href = `#/dashboards/${encodeURIComponent(v.id)}`;
    main.appendChild(title);
    if (v.description) main.appendChild(el('span', 'row-desc', v.description));
    const meta = el('span', 'row-meta');
    meta.appendChild(el('span', 'dash-row-agent', v.agentName));
    if (!v.agentUsable) meta.appendChild(el('span', 'dash-row-unusable', TEXTS.agent_unavailable));
    if (v.lastRefreshedAt) {
      meta.append(el('span', 'sep', '·'), el('span', 'dash-row-when', `${TEXTS.refreshed_at} ${formatValue(v.lastRefreshedAt, 'datetime', locale, timeZone)}`));
    }
    main.appendChild(meta);
    if (v.error) {
      const err = el('span', 'dash-row-error', v.error);
      main.appendChild(err);
      if (v.signInNeeded) {
        const a = el('a', 'dash-row-signin', TEXTS.sign_in_link);
        a.href = '#/connectors';
        main.appendChild(a);
      }
    }
    li.append(main, chipEl(v.chip));
    return li;
  }

  return {
    load,
    show() {
      page.hidden = false;
      data.loaded = false;
      data.error = null;
      render();
      return load();
    },
    hide() { page.hidden = true; seq++; },
    data: () => data,
  };
}
