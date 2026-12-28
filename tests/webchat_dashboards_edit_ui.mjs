// "Save as dashboard" in the viewer (render/dashboardSave.js, the viewer's
// button) and the edit dialog of a saved dashboard (render/dashboardEdit.js),
// plus the two client fixes of dashboards.js (agent_ref length, patchBody
// without a stamp). Run by tests/webchat_dashboards_ui.mjs under the jsdom
// window of tests/test_webchat_ui.mjs. The dialogs take a fake `api`.

import { readFileSync } from 'node:fs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const EVIL = '<img src=x onerror="globalThis.__pwned=1"><b>bold</b>';
const MEDIA = 'application/vnd.sap-btp-agent.dashboard+json';

function apiError(status, detail) {
  return Object.assign(new Error(detail || 'x'), { status, detail });
}

/** A fake api: `answers[name]` is a value, an Error (rejected) or a function of the arguments. */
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
    last: (name) => [...calls].reverse().find((c) => c[0] === name),
    fileUrl: (id, inline) => `/chat/api/files/${id}${inline ? '?inline=1' : ''}`,
    fetchFileBlob: async () => null,
    filePreview: (id) => call('preview', id),
    dashboardAgents: () => call('agents'),
    saveDashboardFromFile: (body) => call('save', body),
    getDashboard: (id) => call('get', id),
    patchDashboard: (id, body) => call('patch', id, body),
    listDashboards: () => call('list'),
    refreshDashboard: (id) => call('refresh', id),
    dashboardStatus: (id) => call('status', id),
    deleteDashboard: (id) => call('delete', id),
  };
}

const SPEC = {
  title: 'BTP spend', description: 'Spend per month',
  widgets: [{ type: 'kpi', title: 'Total', value: 1200, unit: '€' },
    { type: 'table', title: 'Rows', data: { columns: ['Month', 'Spend'], rows: [['2026-10', 1200]] } }],
};
const AGENTS = [
  { ref: 'admin:planner', name: 'planner', kind: 'admin', tier: 'basic' },
  { ref: 'admin:deep', name: 'deep', kind: 'admin', tier: 'advanced' },
  { ref: 'mine:7', name: EVIL, kind: 'mine', tier: 'basic' },
];

function conversation(over = {}) {
  return {
    id: 'c1', kind: 'chat', access: 'advanced', agent_ref: 'admin:planner',
    messages: [
      { id: 'u0', role: 'user', content: 'older question', files: [{ id: 'up1', name: 'mine.dashboard.json', media_type: MEDIA, size: 10 }] },
      { id: 'a0', role: 'assistant', content: '```js\nconst a = 1;\n```', parts: [{ type: 'file', file_id: 'csv1', name: 'rows.csv', media_type: 'text/csv', size: 5 }] },
      { id: 'u1', role: 'user', content: '  Show our BTP spend per month  ' },
      { id: 'a1', role: 'assistant', content: 'Here it is.', parts: [{ type: 'file', file_id: 'f9', name: 'btp-spend.dashboard.json', media_type: MEDIA, size: 900, title: 'BTP spend' }] },
    ],
    ...over,
  };
}

const LAYOUT = {
  version: 2, title: 'Team workload', widgets: [
    { id: 'k', type: 'kpi', title: 'Open items', value: 'totals.open', format: 'number', size: 1, hidden: false },
    { id: 't', type: 'text', title: EVIL, text: 'line', size: 2, hidden: false },
    { id: 'h', type: 'text', title: 'Hidden one', text: 'not shown', size: 1, hidden: true },
  ],
};
function dashboard(over = {}) {
  return {
    id: 'd1', title: 'Team workload', description: 'Open items per person',
    agent: { ref: 'admin:planner', name: 'planner', usable: true },
    refresh_mode: 'manual', refreshing: false, last_refreshed_at: '2026-12-24T08:00:00+00:00', last_refresh_status: 'ok',
    last_refresh_error: null, updated_at: '2026-12-24T08:00:00+00:00', access: 'basic', refresh_prompt: 'Show the workload',
    layout: LAYOUT, revision: 1, stale_after_minutes: 60, stale: false, created_at: '2026-12-20T08:00:00+00:00',
    snapshot: { id: 's1', created_at: '2026-12-24T08:00:00+00:00', data: { totals: { open: 31 } } },
    ...over,
  };
}

const noMarkup = (root) => !root.querySelector('img, b, script') && globalThis.__pwned === undefined;
const lastDialog = (cls) => [...document.querySelectorAll(`dialog.${cls}`)].pop();
const setValue = (node, value) => { node.value = value; node.dispatchEvent(new window.Event('input', { bubbles: true })); node.dispatchEvent(new window.Event('change', { bubbles: true })); };
const submit = (dlg) => dlg.querySelector('form').dispatchEvent(new window.Event('submit', { cancelable: true, bubbles: true }));

export async function runDashboardEditSections({ check, eq }) {
  const DLG = window.HTMLDialogElement.prototype;
  if (!DLG.showModal) { DLG.showModal = function () { this.open = true; }; DLG.close = function () { this.open = false; this.dispatchEvent(new window.Event('close')); }; }
  const D = await import('../static/chat/dashboards.js');
  const V = await import('../static/chat/render/viewer.js');
  const S = await import('../static/chat/render/dashboardSave.js');
  const E = await import('../static/chat/render/dashboardEdit.js');

  console.log('\n== dashboards: the two client fixes of dashboards.js ==');
  {
    const ok = { title: 'T', agent_ref: 'admin:a', refresh_prompt: 'p' };
    const emoji = '\u{1F600}';
    check('agent_ref: 80 UTF-16 units pass, 81 do not (the server\'s text)', eq(D.validateSaveForm({ ...ok, agent_ref: `admin:${'a'.repeat(74)}` }), {})
      && D.validateSaveForm({ ...ok, agent_ref: `admin:${'a'.repeat(75)}` }).agent_ref === 'agent_ref: must be 1 to 80 characters'
      && eq(D.validateSaveForm({ ...ok, agent_ref: emoji.repeat(40) }), {}) && D.validateSaveForm({ ...ok, agent_ref: `a${emoji.repeat(40)}` }).agent_ref === D.RULES.agent_ref);
    check('refresh_prompt: the length is checked before the control characters (the server\'s order)',
      D.validateSaveForm({ ...ok, refresh_prompt: `\u0001${'a'.repeat(4001)}` }).refresh_prompt === D.RULES.prompt_length
      && D.validateSaveForm({ ...ok, refresh_prompt: 'a\u0001' }).refresh_prompt === D.RULES.prompt_control);
    let threw = null;
    try { D.patchBody({ id: 'd1', title: 'x' }, { title: 'y' }); } catch (e) { threw = e; }
    check('patchBody: a dashboard without updated_at throws a clear error, no body without the stamp', threw && /updated_at/.test(threw.message));
    let threw2 = null;
    try { D.patchBody({ id: 'd1', updated_at: '' }, {}); } catch (e) { threw2 = e; }
    check('patchBody: an empty stamp throws too', !!threw2);
  }

  console.log('\n== dashboards: the viewer\'s Save as dashboard button ==');
  const viewerWith = (api, { can = () => true } = {}) => {
    const v = V.createViewer({ api, canSaveDashboard: can });
    document.body.appendChild(v.el);
    return v;
  };
  {
    const api = fakeApi({ preview: (id) => (id === 'csv1' ? { kind: 'text', language: 'csv', text: 'a,b\n1,2' } : { kind: 'dashboard', name: 'x.dashboard.json', dashboard: SPEC }) });
    const v = viewerWith(api);
    const conv = conversation();
    v.setConversation(conv);
    const btn = () => v.el.querySelector('.viewer-save-dashboard');
    v.open('file:f9');
    await tick();
    check('viewer: a dashboard of an answer in a chat conversation has "Save as dashboard"', btn() && !btn().hidden && btn().textContent === 'Save as dashboard');
    v.open('file:csv1');
    await tick();
    check('viewer: no button on another file', btn().hidden);
    v.open(v.items().code[0]);
    await tick();
    check('viewer: no button on a code item', btn().hidden);
    v.open('file:up1');
    await tick();
    check('viewer: no button on a dashboard the user uploaded (only an answer\'s file)', btn().hidden);
    v.setConversation(conversation({ id: 'c2', kind: 'channel' }));
    v.open('file:f9');
    await tick();
    check('viewer: no button in a conversation of kind channel', btn().hidden);
    v.setConversation(null);
    v.open({ key: 'chfile:f9', type: 'file', id: 'f9', name: 'btp-spend.dashboard.json', media_type: MEDIA, url: '/chat/api/channels/ch1/files/f9' });
    await tick();
    check('viewer: no button on a channel\'s file (the channel view)', btn().hidden);
    v.el.remove();
    const off = viewerWith(api, { can: () => false });
    off.setConversation(conversation());
    off.open('file:f9');
    await tick();
    check('viewer: no button while /me says dashboards false', off.el.querySelector('.viewer-save-dashboard').hidden);
    off.el.remove();
    const none = V.createViewer({ api });
    document.body.appendChild(none.el);
    none.setConversation(conversation());
    none.open('file:f9');
    await tick();
    check('viewer: no button without the hook', none.el.querySelector('.viewer-save-dashboard').hidden);
    none.el.remove();
    const src = readFileSync(new URL('../static/chat/render/viewer.js', import.meta.url), 'utf8');
    const lines = src.split('\n').length - (src.endsWith('\n') ? 1 : 0);
    check('viewer.js stays at or under 722 lines', lines <= 722, String(lines));
    const css = readFileSync(new URL('../static/chat/dashboards.css', import.meta.url), 'utf8');
    check('css: hidden wins over the flex boxes (the minutes field, the page header of a 404/422 page) and the toast link takes clicks',
      css.includes('.dash-f-stale-field[hidden]') && css.includes('.dashboard-page [hidden]') && css.includes('.toast.has-action { pointer-events: auto; }'));
    check('css: the list row\'s meta line is --muted (4.5:1 in every theme), not --faint', /\.dash-row \.row-meta \{ color: var\(--muted\); \}/.test(css));
    check('css: the saved dashboards\' KPI delta in the theme\'s status colours, over the inline colour of charts.js',
      css.includes('.dash-v2 .kpi-delta.critical :is(.kpi-arrow, .kpi-delta-value) { color: var(--danger) !important; }')
      && css.includes('.dash-v2 .kpi-delta.good :is(.kpi-arrow, .kpi-delta-value) { color: color-mix(in srgb, var(--ok) 80%, var(--ink)) !important; }'));
  }

  console.log('\n== dashboards: the save dialog ==');
  {
    const api = fakeApi({
      preview: { kind: 'dashboard', name: 'x.dashboard.json', dashboard: SPEC }, agents: AGENTS,
      save: () => apiError(422, 'This dashboard has too many columns to be saved'),
    });
    const v = viewerWith(api);
    v.setConversation(conversation());
    v.open('file:f9');
    await tick();
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const dlg = lastDialog('dash-save');
    const q = (s) => dlg.querySelector(s);
    check('save: the dialog opens with the fixed heading and hint', dlg.open && q('h2').textContent === 'Save as dashboard' && dlg.textContent.includes(D.TEXTS.save_hint));
    check('save: the title is prefilled with the dashboard\'s', q('.dash-f-title').value === 'BTP spend');
    check('save: the refresh request is the user message right before the answer (trimmed)', q('.dash-f-prompt').value === 'Show our BTP spend per month');
    check('save: the agent is the conversation\'s when it may refresh', q('.dash-f-agent').value === 'admin:planner' && api.count('agents') === 1);
    const options = [...q('.dash-f-agent').options];
    check('save: the agents of GET .../agents, grouped admin then mine, names as text (no empty choice once one is picked)', options.length === 3
      && eq([...q('.dash-f-agent').querySelectorAll('optgroup')].map((g) => g.label), ['Admin agents', 'My agents'])
      && options[2].textContent === EVIL && options[2].value === 'mine:7' && noMarkup(dlg));
    check('save: refresh mode "Only when I click Refresh"; the minutes only for on open', q('.dash-f-mode').value === 'manual' && q('.dash-f-stale-field').hidden);
    setValue(q('.dash-f-mode'), 'on_open');
    check('save: on open shows the minutes (60)', !q('.dash-f-stale-field').hidden && q('.dash-f-stale').value === '60');

    // client checks: the server's texts, nothing sent
    setValue(q('.dash-f-title'), '   ');
    setValue(q('.dash-f-prompt'), 'a\u0001b');
    setValue(q('.dash-f-stale'), '4');
    submit(dlg);
    await tick();
    const errOf = (sel) => q(sel).closest('.field').querySelector('.field-error').textContent;
    check('save: client checks show the server\'s texts and send nothing', errOf('.dash-f-title') === D.RULES.title && errOf('.dash-f-prompt') === D.RULES.prompt_control
      && errOf('.dash-f-stale') === D.RULES.stale && api.count('save') === 0 && q('.dash-f-title').getAttribute('aria-invalid') === 'true');
    setValue(q('.dash-f-title'), 'My spend');
    setValue(q('.dash-f-prompt'), 'Show spend\r\nper month');
    setValue(q('.dash-f-stale'), '30');
    setValue(q('.dash-f-agent'), '');
    submit(dlg);
    await tick();
    check('save: no agent picked: the dialog\'s own text', errOf('.dash-f-agent') === D.TEXTS.pick_agent && api.count('save') === 0);
    setValue(q('.dash-f-agent'), 'admin:deep');
    submit(dlg);
    await tick();
    check('save: the POST body of the contract', eq(api.last('save')[1], { file_id: 'f9', title: 'My spend', agent_ref: 'admin:deep', refresh_prompt: 'Show spend\nper month', refresh_mode: 'on_open', stale_after_minutes: 30 }));
    const line = q('.form-error');
    check('save: a 422 of the server is shown as it is, the dialog stays', dlg.open && !line.hidden && line.textContent === 'This dashboard has too many columns to be saved');
    check('save: after a refusal that names no field the focus is on the error line, inside the dialog', document.activeElement === line && line.tabIndex === -1);
    api.calls.length = 0;
    const answers = { save: () => apiError(422, 'body.<unknown field>: Extra inputs are not permitted') };
    Object.assign(api, { saveDashboardFromFile: (body) => { api.calls.push(['save', body]); return Promise.reject(answers.save()); } });
    submit(dlg);
    await tick();
    check('save: a shape 422 naming <unknown field> is shown as it is', line.textContent === 'body.<unknown field>: Extra inputs are not permitted');
    answers.save = () => apiError(422, D.RULES.title);
    submit(dlg);
    await tick();
    check('save: a 422 that names a field marks it and focuses it', errOf('.dash-f-title') === D.RULES.title && document.activeElement === q('.dash-f-title') && line.hidden);
    answers.save = () => apiError(404, 'No such file');
    submit(dlg);
    await tick();
    check('save: a 404 shows the server\'s text', line.textContent === 'No such file');
    answers.save = () => apiError(500, 'Traceback secret');
    submit(dlg);
    await tick();
    check('save: another failure is a fixed text (never the server\'s)', line.textContent === D.TEXTS.save_failed);
    answers.save = () => ({ id: 'new/1', title: 'My spend' });
    api.saveDashboardFromFile = (body) => { api.calls.push(['save', body]); return Promise.resolve(answers.save()); };
    let toasts = document.getElementById('toasts');
    if (!toasts) { toasts = document.createElement('div'); toasts.id = 'toasts'; toasts.className = 'toasts'; document.body.appendChild(toasts); }
    submit(dlg);
    await tick();
    const toast = [...toasts.querySelectorAll('.toast')].pop();
    const open = toast?.querySelector('a.toast-open');
    check('save: success closes the dialog and shows a toast with Open', !dlg.open && toast && toast.textContent.startsWith(D.TEXTS.saved)
      && open && open.textContent === 'Open' && open.getAttribute('href') === '#/dashboards/new%2F1' && toast.classList.contains('has-action'));
    check('save: the focus is back on "Save as dashboard"', document.activeElement === v.el.querySelector('.viewer-save-dashboard'));
    const T = await import('../static/chat/render/toast.js');
    check('toast: one path: showToast without an action is a plain toast', (() => {
      const box = document.createElement('div');
      const t = T.showToast('Plain', { kind: 'error', box });
      return t.className === 'toast error' && t.textContent === 'Plain' && box.contains(t) && !t.querySelector('a');
    })());
    check('toast: in its own module; neither app.js nor the save dialog keeps a copy', !('showToast' in S)
      && readFileSync(new URL('../static/chat/app.js', import.meta.url), 'utf8').includes("import { showToast } from './render/toast.js';"));
    // a route change closes the dialog; its listener goes with it
    const adds = [];
    const removes = [];
    const origAdd = window.addEventListener;
    const origRemove = window.removeEventListener;
    window.addEventListener = function (type, ...rest) { if (type === 'hashchange') adds.push(rest[0]); return origAdd.call(this, type, ...rest); };
    window.removeEventListener = function (type, ...rest) { if (type === 'hashchange') removes.push(rest[0]); return origRemove.call(this, type, ...rest); };
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const routed = lastDialog('dash-save');
    window.dispatchEvent(new window.HashChangeEvent('hashchange'));
    window.addEventListener = origAdd;
    window.removeEventListener = origRemove;
    check('save: a hash route change (Back, the address bar) closes the dialog and removes its listener', !routed.open && adds.length === 1 && removes.length === 1 && removes[0] === adds[0]);
    v.el.remove();
  }
  {
    // the conversation's agent cannot refresh: none is picked; an empty list says so
    const api = fakeApi({ preview: { kind: 'dashboard', dashboard: SPEC }, agents: AGENTS });
    const v = viewerWith(api);
    v.setConversation(conversation({ agent_ref: 'admin:mailer' }));
    v.open('file:f9');
    await tick();
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const dlg = lastDialog('dash-save');
    check('save: an agent that is not in the list is not prefilled', dlg.querySelector('.dash-f-agent').value === '');
    dlg.close();
    v.setConversation(conversation({ id: 'c3', agent_ref: null }));
    v.open('file:f9');
    await tick();
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    check('save: the orchestrator conversation: no agent prefilled', lastDialog('dash-save').querySelector('.dash-f-agent').value === '');
    lastDialog('dash-save').close();
    check('save: a request that stands alone has no note', !dlg.querySelector('.dash-f-prompt-note'));
    const back = conversation({ id: 'c4' });
    back.messages = back.messages.map((m) => (m.id === 'u1' ? { ...m, content: 'create me a dashboard for it' } : m));
    v.setConversation(back);
    v.open('file:f9');
    await tick();
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const backDlg = lastDialog('dash-save');
    check('save: a message that points back is not filled in, and the dialog says why',
      backDlg.querySelector('.dash-f-prompt').value === '' && backDlg.querySelector('.dash-f-prompt-note')?.textContent === D.TEXTS.save_prompt_note);
    backDlg.close();
    v.setConversation(conversation({ id: 'c3', agent_ref: null }));
    v.open('file:f9');
    await tick();
    api.dashboardAgents = () => Promise.resolve([]);
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const empty = lastDialog('dash-save');
    check('save: no agent may refresh: the fixed text, Save disabled', empty.textContent.includes(D.TEXTS.no_agents) && empty.querySelector('.dash-save-submit').disabled);
    empty.close();
    api.dashboardAgents = () => Promise.reject(apiError(500, 'boom'));
    v.el.querySelector('.viewer-save-dashboard').click();
    await tick();
    const failed = lastDialog('dash-save');
    check('save: agents that cannot be read: a fixed text, Save disabled', failed.textContent.includes(D.TEXTS.agents_failed) && !failed.textContent.includes('boom') && failed.querySelector('.dash-save-submit').disabled);
    failed.close();
    v.el.remove();
  }

  console.log('\n== dashboards: the edit dialog ==');
  {
    const fresh = dashboard({ title: 'Renamed elsewhere', updated_at: '2026-12-27T10:00:00+00:00', revision: 2 });
    const api = fakeApi({ agents: AGENTS, patch: (id, body) => dashboard({ ...body, updated_at: '2026-12-28T09:00:00+00:00' }), get: fresh });
    const notes = [];
    const editor = E.createDashboardEdit({ api, notify: (t, k) => notes.push([t, k]) });
    const saved = [];
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    await editor.open(dashboard(), { onSaved: (d) => saved.push(d), returnFocus: opener });
    const dlg = lastDialog('dash-edit');
    const q = (s) => dlg.querySelector(s);
    check('edit: the dialog opens prefilled', dlg.open && q('h2').textContent === 'Edit dashboard' && q('.dash-f-title').value === 'Team workload'
      && q('.dash-f-desc').value === 'Open items per person' && q('.dash-f-prompt').value === 'Show the workload' && q('.dash-f-mode').value === 'manual'
      && q('.dash-f-agent').value === 'admin:planner');
    const rows = () => [...dlg.querySelectorAll('li.dash-edit-widget')];
    check('edit: one row per widget in layout order, titles as text, the hidden one marked', eq(rows().map((r) => r.querySelector('.dash-w-title').textContent), ['Open items', EVIL, 'Hidden one'])
      && noMarkup(dlg) && rows()[2].querySelector('.dash-w-hidden') && !rows()[2].querySelector('.dash-w-hidden').hidden && rows()[0].querySelector('.dash-w-hidden').hidden);
    check('edit: Move up of the first and Move down of the last are disabled; every control is a button', rows()[0].querySelector('.dash-w-up').disabled && rows()[2].querySelector('.dash-w-down').disabled
      && rows().every((r) => [...r.querySelectorAll('.dash-w-up, .dash-w-down, .dash-w-toggle')].every((b) => b.tagName === 'BUTTON' && b.type === 'button')));
    check('edit: the buttons name their widget for a screen reader', rows()[0].querySelector('.dash-w-down').getAttribute('aria-label') === 'Move down: Open items');
    // nothing changed: Save closes without a PATCH
    submit(dlg);
    await tick();
    check('edit: nothing changed: Save closes, no PATCH', !dlg.open && api.count('patch') === 0 && saved.length === 0);
    await editor.open(dashboard(), { onSaved: (d) => saved.push(d), returnFocus: opener });
    const d2 = lastDialog('dash-edit');
    const r2 = () => [...d2.querySelectorAll('li.dash-edit-widget')];
    r2()[0].querySelector('.dash-w-down').click();
    check('edit: Move down moves the widget; the focus stays on its button', eq(r2().map((r) => r.dataset.id), ['t', 'k', 'h']) && document.activeElement === r2()[1].querySelector('.dash-w-down'));
    r2()[1].querySelector('.dash-w-down').click();
    check('edit: at the bottom the focus goes to its Move up', eq(r2().map((r) => r.dataset.id), ['t', 'h', 'k']) && document.activeElement === r2()[2].querySelector('.dash-w-up'));
    r2()[0].querySelector('.dash-w-toggle').click();
    check('edit: Hide marks the widget hidden and the button says Show', r2()[0].querySelector('.dash-w-toggle').textContent === 'Show' && !r2()[0].querySelector('.dash-w-hidden').hidden
      && r2()[0].querySelector('.dash-w-toggle').getAttribute('aria-pressed') === 'true');
    submit(d2);
    await tick();
    check('edit: the PATCH body of a reorder and a hide: the stamp and the full widget list only', eq(api.last('patch'), ['patch', 'd1', {
      expected_updated_at: '2026-12-24T08:00:00+00:00',
      widgets: [{ id: 't', hidden: true }, { id: 'h', hidden: true }, { id: 'k', hidden: false }],
    }]));
    check('edit: success closes, says so and hands the answer to the page', !d2.open && saved.length === 1 && saved[0].updated_at === '2026-12-28T09:00:00+00:00'
      && notes.some(([t]) => t === D.TEXTS.changes_saved) && document.activeElement === opener);

    // fields: the description emptied is null, the mode and the minutes, a new agent
    await editor.open(dashboard(), { onSaved: (d) => saved.push(d) });
    const d3 = lastDialog('dash-edit');
    setValue(d3.querySelector('.dash-f-desc'), '');
    setValue(d3.querySelector('.dash-f-mode'), 'on_open');
    setValue(d3.querySelector('.dash-f-stale'), '15');
    setValue(d3.querySelector('.dash-f-agent'), 'mine:7');
    submit(d3);
    await tick();
    check('edit: changed fields only, description emptied is null', eq(api.last('patch')[2], { expected_updated_at: '2026-12-24T08:00:00+00:00',
      refresh_mode: 'on_open', stale_after_minutes: 15, description: null, agent_ref: 'mine:7' }));

    // client checks before anything is sent
    await editor.open(dashboard());
    const d4 = lastDialog('dash-edit');
    const n = api.count('patch');
    setValue(d4.querySelector('.dash-f-title'), 'x'.repeat(121));
    setValue(d4.querySelector('.dash-f-desc'), 'd'.repeat(301));
    setValue(d4.querySelector('.dash-f-prompt'), '');
    submit(d4);
    await tick();
    const errOf = (dlgx, sel) => dlgx.querySelector(sel).closest('.field').querySelector('.field-error').textContent;
    check('edit: client checks with the server\'s texts, nothing sent', errOf(d4, '.dash-f-title') === D.RULES.title && errOf(d4, '.dash-f-desc') === D.RULES.description
      && errOf(d4, '.dash-f-prompt') === D.RULES.prompt_length && api.count('patch') === n && d4.open);
    d4.close();
  }
  {
    // 409: the server's text, the dashboard read again, the form filled from it
    const fresh = dashboard({ title: 'Renamed elsewhere', updated_at: '2026-12-27T10:00:00+00:00', revision: 2 });
    let conflict = true;
    const api = fakeApi({
      agents: AGENTS, get: fresh,
      patch: (id, body) => (conflict ? apiError(409, 'The dashboard was changed meanwhile: reload it') : dashboard({ ...body, title: body.title, updated_at: '2026-12-28T09:00:00+00:00' })),
    });
    const saved = [];
    const editor = E.createDashboardEdit({ api, notify: () => {} });
    await editor.open(dashboard(), { onSaved: (d) => saved.push(d) });
    const dlg = lastDialog('dash-edit');
    setValue(dlg.querySelector('.dash-f-title'), 'Mine');
    submit(dlg);
    await tick();
    const line = dlg.querySelector('.form-error');
    check('edit 409: a fixed text says the form shows the current version, the dialog stays', dlg.open && line.textContent === D.TEXTS.changed_elsewhere);
    check('edit 409: the focus is on the error line, inside the dialog', document.activeElement === line);
    check('edit 409: the dashboard is read again and the form shows it', api.count('get') === 1 && dlg.querySelector('.dash-f-title').value === 'Renamed elsewhere');
    check('edit 409: the page gets the fresh dashboard', saved.length === 1 && saved[0].updated_at === '2026-12-27T10:00:00+00:00');
    conflict = false;
    setValue(dlg.querySelector('.dash-f-title'), 'Mine');
    submit(dlg);
    await tick();
    check('edit 409: the next Save sends the fresh stamp', eq(api.last('patch')[2], { expected_updated_at: '2026-12-27T10:00:00+00:00', title: 'Mine' }) && !dlg.open);

    // a 422 of the server (also the unreadable version) is shown as it is
    const api2 = fakeApi({ agents: AGENTS, patch: () => apiError(422, 'This dashboard cannot be shown in this version.') });
    const ed2 = E.createDashboardEdit({ api: api2, notify: () => {} });
    await ed2.open(dashboard());
    const d2 = lastDialog('dash-edit');
    setValue(d2.querySelector('.dash-f-title'), 'Other');
    submit(d2);
    await tick();
    check('edit 422: the server\'s text in the error line', d2.open && d2.querySelector('.form-error').textContent === 'This dashboard cannot be shown in this version.');
    check('edit 422: the focus is on the error line', document.activeElement === d2.querySelector('.form-error'));
    api2.patchDashboard = (id, body) => { api2.calls.push(['patch', id, body]); return Promise.reject(apiError(422, D.RULES.description)); };
    setValue(d2.querySelector('.dash-f-desc'), 'x');
    submit(d2);
    await tick();
    check('edit 422 naming a field: the field is marked and focused', document.activeElement === d2.querySelector('.dash-f-desc')
      && d2.querySelector('.dash-f-desc').closest('.field').querySelector('.field-error').textContent === D.RULES.description);
    d2.close();

    // 409 and the read again fails: a fixed text, Save disabled
    const api5 = fakeApi({ agents: AGENTS, get: apiError(500, 'boom'), patch: apiError(409, 'The dashboard was changed meanwhile: reload it') });
    const ed5 = E.createDashboardEdit({ api: api5, notify: () => {} });
    await ed5.open(dashboard());
    const d5 = lastDialog('dash-edit');
    setValue(d5.querySelector('.dash-f-title'), 'Mine');
    submit(d5);
    await tick();
    check('edit 409, read again failed: "could not reload", Save disabled', d5.querySelector('.form-error').textContent === D.TEXTS.reload_failed
      && d5.querySelector('.dash-edit-submit').disabled && document.activeElement === d5.querySelector('.form-error'));
    submit(d5);
    await tick();
    check('edit 409, read again failed: a further Save sends nothing', api5.count('patch') === 1);
    d5.close();

    // a route change closes the edit dialog
    const ed6 = E.createDashboardEdit({ api: fakeApi({ agents: AGENTS }), notify: () => {} });
    await ed6.open(dashboard());
    const d6 = lastDialog('dash-edit');
    window.dispatchEvent(new window.HashChangeEvent('hashchange'));
    check('edit: a hash route change closes the dialog', !d6.open && !ed6.isOpen());

    // before the agents arrived the current agent is not marked
    let giveAgents;
    const api7 = fakeApi({ agents: AGENTS });
    api7.dashboardAgents = () => new Promise((r) => { giveAgents = r; });
    const ed7 = E.createDashboardEdit({ api: api7, notify: () => {} });
    const opening = ed7.open(dashboard());
    await tick();
    const d7 = lastDialog('dash-edit');
    check('edit: before the agent list arrived the current agent is not marked "(no longer available)"', d7.querySelector('.dash-f-agent').selectedOptions[0]?.textContent === 'planner');
    giveAgents(AGENTS);
    await opening;
    d7.close();

    // the agent of the dashboard no longer in the list: kept, marked
    const api3 = fakeApi({ agents: AGENTS.slice(0, 1) });
    const ed3 = E.createDashboardEdit({ api: api3, notify: () => {} });
    await ed3.open(dashboard({ agent: { ref: 'mine:gone', name: null, usable: false } }));
    const d3 = lastDialog('dash-edit');
    const sel = d3.querySelector('.dash-f-agent');
    check('edit: an agent no longer offered stays selected, marked as no longer available', sel.value === 'mine:gone'
      && sel.selectedOptions[0].textContent === `${D.TEXTS.agent_gone} ${D.TEXTS.not_available}`);
    d3.close();

    // agents that cannot be read: the current agent only, a fixed text, Save still works for the other fields
    const api4 = fakeApi({ agents: apiError(500, 'boom'), patch: (id, body) => dashboard({ ...body }) });
    const ed4 = E.createDashboardEdit({ api: api4, notify: () => {} });
    await ed4.open(dashboard());
    const d4 = lastDialog('dash-edit');
    check('edit: agents that cannot be read: the current agent kept (not marked), a fixed text', d4.querySelector('.dash-f-agent').value === 'admin:planner'
      && d4.querySelector('.dash-f-agent').selectedOptions[0].textContent === 'planner'
      && d4.textContent.includes(D.TEXTS.agents_failed) && !d4.textContent.includes('boom'));
    d4.close();
  }

  console.log('\n== dashboards: Edit on the page, through the route ==');
  {
    const R = await import('../static/chat/dashboardsRoute.js');
    const root = document.createElement('div');
    document.body.appendChild(root);
    const api = fakeApi({ get: dashboard(), agents: AGENTS, patch: (id, body) => dashboard({ ...body, title: body.title || 'Team workload', updated_at: '2026-12-28T09:00:00+00:00' }) });
    const watch = { active: () => true, onWake: () => () => {}, onIdle: () => () => {} };
    const route = R.createDashboardsRoute(root, { api, notify: () => {}, watch, locale: 'en-US', timeZone: 'UTC' });
    await route.open('#/dashboards/d1');
    await tick();
    root.querySelector('.dash-more').click();
    const edit = root.querySelector('.dash-menu-edit');
    check('route: the page has Edit (the edit dialog is wired)', !!edit && !edit.disabled);
    edit.click();
    await tick();
    const dlg = lastDialog('dash-edit');
    check('route: Edit opens the edit dialog with the dashboard shown', dlg.open && dlg.querySelector('.dash-f-title').value === 'Team workload');
    setValue(dlg.querySelector('.dash-f-title'), 'Renamed here');
    submit(dlg);
    await tick();
    check('route: what was saved is shown on the page; the focus is back on the menu button', root.querySelector('.dash-page-title').textContent === 'Renamed here'
      && document.activeElement === root.querySelector('.dash-more'));
    route.hide();
    root.remove();
  }
}
