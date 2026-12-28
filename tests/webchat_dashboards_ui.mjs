// The saved dashboards sections of the web chat suite: static/chat/paths.js
// (held to the Python reader by the shared case table), the pure helpers of
// static/chat/dashboards.js and the dashboards calls of static/chat/api.js.
// Imported and run by tests/test_webchat_ui.mjs, which owns the jsdom window.

import { readFileSync } from 'node:fs';
import { fakeFetch } from './webchat_channels_ui.mjs';

const CASES = JSON.parse(readFileSync(new URL('./fixtures/json_paths_cases.json', import.meta.url), 'utf8'));

export async function runDashboardSections({ check, eq }) {
  const P = await import('../static/chat/paths.js');
  const D = await import('../static/chat/dashboards.js');

  console.log('\n== dashboards: paths.js against the shared case table ==');
  {
    check('the case table has at least 40 cases', CASES.length >= 40, String(CASES.length));
    const wrong = [];
    for (const c of CASES) {
      let valid = true;
      try { P.parseBinding(c.path); } catch { valid = false; }
      const [found, value] = P.resolve(c.data, c.path);
      if (valid !== c.valid || found !== c.found || !eq(value ?? null, c.value)) wrong.push(c.note);
    }
    check('every case equals the Python answer (valid, found, value)', wrong.length === 0, wrong.join(' | '));
    check('parseBinding: keys and indexes as steps', eq(P.parseBinding('a.b[0].c[12]'), ['a', 'b', 0, 'c', 12]));
    let text = '';
    try { P.parseBinding('a[-1]'); } catch (e) { text = e.message; }
    check('parseBinding: a refusal is one fixed text that never repeats the path', text === P.INVALID_PATH && !text.includes('-1'));
    check('parseBinding: not a string is refused', [null, 1, ['a'], {}].every((v) => { try { P.parseBinding(v); return false; } catch { return true; } }));
  }

  console.log('\n== dashboards: paths.js walks own properties only ==');
  {
    const proto = Object.create({ inherited: 1 });
    proto.own = 2;
    check('an inherited key is not found', eq(P.resolve(proto, 'inherited'), [false, null]) && eq(P.resolve(proto, 'own'), [true, 2]));
    check('__proto__ / constructor of a plain object find nothing', eq(P.resolve({}, '__proto__'), [false, null]) && eq(P.resolve({ a: {} }, 'a.constructor'), [false, null]));
    check('constructor.prototype is never reached', eq(P.resolve({}, 'constructor.prototype'), [false, null]));
    const parsed = JSON.parse('{"__proto__": {"x": 5}}');
    check('an own __proto__ key (as JSON.parse makes it) is read as data', eq(P.resolve(parsed, '__proto__.x'), [true, 5]));
    check('length of a list or a string is no key', eq(P.resolve({ l: [1] }, 'l.length'), [false, null]) && eq(P.resolve({ s: 'ab' }, 's.length'), [false, null]));
    check('resolve takes parsed steps; a negative index or a leading index finds nothing',
      eq(P.resolve({ a: [1, 2] }, ['a', 1]), [true, 2]) && eq(P.resolve({ a: [1, 2] }, ['a', -1]), [false, null]) && eq(P.resolve([1], [0]), [false, null]));
    check('resolve never throws on odd input', eq(P.resolve(undefined, 'a'), [false, null]) && eq(P.resolve({ a: 1 }, 42), [false, null]));
  }

  console.log('\n== dashboards: chips, error texts, summaries ==');
  {
    check('statusChip: the four chips of the contract', D.statusChip({ refreshing: true, last_refresh_status: 'ok' }).text === 'Refreshing…'
      && D.statusChip({ last_refresh_status: 'ok' }).text === 'Up to date' && D.statusChip({ last_refresh_status: 'failed' }).text === 'Refresh failed'
      && D.statusChip({ last_refresh_status: 'never' }).text === 'Never refreshed' && D.statusChip({}).text === 'Never refreshed');
    check('errorText: every code of the contract is worded',
      D.errorText('sign_in_needed') === 'A service this dashboard uses needs you to sign in again.'
      && D.errorText('agent_unavailable') === 'The agent of this dashboard is no longer available to you. Pick another agent in Edit.'
      && D.errorText('invalid_data') === 'The agent did not return data in the expected form. Try again.'
      && D.errorText('no_result') === 'The agent answered without data. Try again.'
      && D.errorText('timeout') === 'The refresh took longer than 5 minutes and was stopped.'
      && D.errorText('model_unavailable') === 'The model is not available right now. Try again later.'
      && D.errorText('run_failed') === 'The refresh failed. Try again.'
      && D.errorText('interrupted') === 'The refresh was interrupted by a restart. Try again.'
      && D.errorText('canceled') === 'The refresh was stopped. Try again.');
    check('errorText: an unknown code reads as a failed refresh, never the code; none is empty',
      D.errorText('<b>x</b>') === D.ERROR_TEXTS.run_failed && D.errorText('toString') === D.ERROR_TEXTS.run_failed && D.errorText(null) === '');
    const v = D.summaryView({ id: 'd1', title: 'Team', description: null, agent: { ref: 'mine:9', name: null, usable: false },
      refresh_mode: 'on_open', refreshing: false, last_refreshed_at: '2026-12-24T08:00:00Z', last_refresh_status: 'failed',
      last_refresh_error: 'timeout', updated_at: '2026-12-24T08:00:00Z' });
    check('summaryView: a failed refresh carries its chip and text', v.chip.text === 'Refresh failed' && v.error === D.ERROR_TEXTS.timeout && v.description === '');
    check('summaryView: a gone personal agent is named by a fixed text', v.agentName === D.TEXTS.agent_gone && v.agentUsable === false && v.onOpen === true);
    check('summaryView: no error line when the last refresh did not fail',
      D.summaryView({ id: 'd2', title: 'T', agent: { ref: 'admin:x', name: 'x', usable: true }, last_refresh_status: 'ok', last_refresh_error: 'timeout' }).error === '');
  }

  console.log('\n== dashboards: formatValue ==');
  {
    // ICU writes a narrow no-break space before AM/PM in newer versions
    const f = (v, fmt, tz = 'UTC') => D.formatValue(v, fmt, 'en-US', tz).replace(/\u202f/g, ' ');
    check('number', f(1234.567, 'number') === '1,234.57' && f(0, 'number') === '0');
    check('percent: the value is in points (as a chat dashboard reads it)', f(45, 'percent') === '45%' && f(12.5, 'percent') === '12.5%');
    check('currency: two decimals, no currency guessed', f(1234.5, 'currency') === '1,234.50');
    check('hours', f(142.5, 'hours') === '142.5 h' && f(1, 'hours') === '1 h');
    check('date: a date-only value is that calendar day in every time zone',
      f('2026-12-24', 'date', 'America/Los_Angeles') === 'Dec 24, 2026' && f('2026-12-24', 'date', 'Pacific/Auckland') === 'Dec 24, 2026');
    check('date: an instant is read in the time zone', f('2026-12-24T23:30:00Z', 'date', 'Europe/Paris') === 'Dec 25, 2026');
    check('datetime and time in the time zone', f('2026-12-24T08:05:00Z', 'datetime', 'Europe/Paris') === 'Dec 24, 2026, 9:05 AM'
      && f('2026-12-24T08:05:00+00:00', 'time', 'Europe/Paris') === '9:05 AM');
    check('an instant without an offset is read as UTC', f('2026-12-24T08:05:00', 'time', 'Europe/Paris') === '9:05 AM');
    check('text and the empty value', f('a <b>', 'text') === 'a <b>' && f(null, 'number') === D.EMPTY && f(undefined, 'text') === D.EMPTY);
    check('a value of the wrong kind is shown as it is, not coerced', f('12', 'number') === '12' && f('soon', 'date') === 'soon' && f(true, 'number') === 'true');
    check('a list of values reads as a list; an object is not shown', f(['a', 'b', 3], 'text') === 'a, b, 3' && f({ a: 1 }, 'text') === D.EMPTY);
    check('an unknown format reads as text', f(5, 'bogus') === '5');
    check('a bad locale or time zone does not throw', typeof D.formatValue(5, 'number', 'xx-??', 'Not/AZone') === 'string'
      && typeof D.formatValue('2026-12-24T08:00:00Z', 'datetime', 'en-US', 'Not/AZone') === 'string');
  }

  console.log('\n== dashboards: agenda grouped by local day ==');
  {
    const fields = { start: 'start', end: 'end', title: 'title' };
    const items = [
      { title: 'late', start: '2026-12-24T23:30:00Z', end: '2026-12-25T00:30:00Z' },
      { title: 'early', start: '2026-12-24T08:00:00Z' },
      { title: 'all day', start: '2026-12-25' },
      { title: 'broken', start: 'tomorrow' },
      'not an item',
      { title: 'none' },
    ];
    const g = D.groupAgendaByDay(items, fields, 'Europe/Paris');
    check('across midnight in Paris the 23:30 UTC item is on the 25th', eq(g.map((d) => d.day), ['2026-12-24', '2026-12-25', null])
      && eq(g[0].items.map((i) => i.title), ['early']) && eq(g[1].items.map((i) => i.title), ['all day', 'late']));
    check('a date-only start is an all-day item, listed first of its day', g[1].items[0].allDay === true && g[1].items[1].allDay === false);
    check('items without a readable start come last, under no day; a non-object is left out',
      eq(g[2].items.map((i) => i.title), ['broken', 'none']) && g.flatMap((d) => d.items).length === 5);
    check('each entry keeps the item, its index and its start / end', g[1].items[1].index === 0 && g[1].items[1].end instanceof Date && g[0].items[0].end === null);
    const utc = D.groupAgendaByDay(items, fields, 'UTC');
    check('the same items in UTC stay on the 24th', eq(utc[0].items.map((i) => i.title), ['early', 'late']));
    check('not a list, no start field: nothing', eq(D.groupAgendaByDay(null, fields, 'UTC'), []) && eq(D.groupAgendaByDay(items, {}, 'UTC').map((d) => d.day), [null]));
  }

  console.log('\n== dashboards: staleness ==');
  {
    const now = new Date('2026-12-24T12:00:00Z');
    const d = (o) => ({ refresh_mode: 'on_open', stale_after_minutes: 60, refreshing: false, agent: { ref: 'admin:a', name: 'a', usable: true },
      last_refresh_status: 'ok', snapshot: { id: 's', created_at: '2026-12-24T10:30:00Z', data: {} }, ...o });
    check('on open and older than the limit: stale', D.isStale(d({}), now) === true);
    check('within the limit: not stale', D.isStale(d({ stale_after_minutes: 120 }), now) === false);
    check('manual: never stale', D.isStale(d({ refresh_mode: 'manual' }), now) === false);
    check('no snapshot: stale', D.isStale(d({ snapshot: null }), now) === true);
    check('shouldRefreshOnOpen: not while a refresh runs', D.shouldRefreshOnOpen(d({}), now) === true && D.shouldRefreshOnOpen(d({ refreshing: true }), now) === false);
    check('shouldRefreshOnOpen: not when the agent cannot refresh it (or the answer does not say it can)',
      D.shouldRefreshOnOpen(d({ agent: { ref: 'mine:9', name: null, usable: false } }), now) === false && D.shouldRefreshOnOpen(d({ agent: null }), now) === false);
    check('shouldRefreshOnOpen: not after a failed refresh (Retry is by hand); a never refreshed one still is',
      D.shouldRefreshOnOpen(d({ last_refresh_status: 'failed', last_refresh_error: 'timeout' }), now) === false
      && D.shouldRefreshOnOpen(d({ last_refresh_status: 'never', snapshot: null }), now) === true);
    check('refusedField: the form field a server text names, else null', D.refusedField(D.RULES.title) === 'title'
      && D.refusedField('stale_after_minutes: must be a whole number from 5 to 10,080') === 'stale_after_minutes'
      && D.refusedField('This dashboard has too many columns to be saved') === null && D.refusedField('body.<unknown field>: x') === null
      && D.refusedField('constructor: x') === null && D.refusedField(null) === null);
    check('kpiNumber: the locale, compact from 10,000', D.kpiNumber(1234.5, 'en-US') === '1,234.5' && D.kpiNumber(1234.5, 'de-DE') === '1.234,5'
      && D.kpiNumber(12345, 'en-US') === '12.3K' && D.kpiNumber(null, 'en-US') === D.EMPTY && D.kpiNumber(31, 'en-US') === '31');
    check('an unreadable stamp falls back to the server\'s flag', D.isStale(d({ snapshot: { created_at: 'x' }, stale: false }), now) === false
      && D.isStale(d({ snapshot: { created_at: 'x' }, stale: true }), now) === true);
  }

  console.log('\n== dashboards: patchBody ==');
  {
    const dash = {
      title: 'Team', description: null, refresh_prompt: 'p', refresh_mode: 'manual', stale_after_minutes: 60,
      agent: { ref: 'admin:a', name: 'a', usable: true }, updated_at: '2026-12-24T08:00:00.123456+00:00',
      layout: { widgets: [{ id: 'w0', hidden: false }, { id: 'w1', hidden: true }, { id: 'w2' }] },
    };
    check('nothing edited: only the stamp', eq(D.patchBody(dash, {}), { expected_updated_at: dash.updated_at }));
    check('changed fields only, as typed; an empty description is null',
      eq(D.patchBody(dash, { title: 'New', description: '', refresh_prompt: 'p', refresh_mode: 'on_open', stale_after_minutes: 30, agent_ref: 'admin:a' }),
        { expected_updated_at: dash.updated_at, title: 'New', refresh_mode: 'on_open', stale_after_minutes: 30 }));
    check('a new description and agent are sent', eq(D.patchBody(dash, { description: 'd', agent_ref: 'mine:1' }), { expected_updated_at: dash.updated_at, description: 'd', agent_ref: 'mine:1' }));
    const moved = D.patchBody(dash, { widgets: [{ id: 'w2', hidden: true }, { id: 'w0', hidden: false }] });
    check('widgets: a full permutation, missing ones after in stored order with their stored state',
      eq(moved.widgets, [{ id: 'w2', hidden: true }, { id: 'w0', hidden: false }, { id: 'w1', hidden: true }]) && moved.expected_updated_at === dash.updated_at);
    const odd = D.patchBody(dash, { widgets: [{ id: 'zz', hidden: true }, { id: 'w1', hidden: 'yes' }, { id: 'w1', hidden: false }] });
    check('widgets: unknown ids and repeats are dropped, a non-boolean keeps the stored state',
      eq(odd.widgets, [{ id: 'w1', hidden: true }, { id: 'w0', hidden: false }, { id: 'w2', hidden: false }]));
    check('widgets: the stored order and state unchanged are not sent', !('widgets' in D.patchBody(dash, { widgets: [{ id: 'w0', hidden: false }] })));
  }

  console.log('\n== dashboards: validateSaveForm (the server\'s texts) ==');
  {
    const ok = { title: 'Team', agent_ref: 'admin:a', refresh_prompt: 'Show it', refresh_mode: 'manual', stale_after_minutes: 60 };
    check('a good form passes', eq(D.validateSaveForm(ok), {}));
    const emoji = '\u{1F600}';
    check('title: 60 emoji pass (120 UTF-16 units), 61 do not', eq(D.validateSaveForm({ ...ok, title: emoji.repeat(60) }), {})
      && D.validateSaveForm({ ...ok, title: emoji.repeat(61) }).title === 'title: must be 1 to 120 characters on one line');
    check('title: blank, or only control characters, is refused; whitespace is collapsed as the server does',
      D.validateSaveForm({ ...ok, title: ' \t ' }).title === D.RULES.title && D.validateSaveForm({ ...ok, title: '\u0007' }).title === D.RULES.title
      && eq(D.validateSaveForm({ ...ok, title: `${'a'.repeat(60)}     ${'b'.repeat(59)}` }), {}));
    check('description: 300 units pass, 301 do not; absent or null is fine',
      eq(D.validateSaveForm({ ...ok, description: 'd'.repeat(300) }), {}) && D.validateSaveForm({ ...ok, description: 'd'.repeat(301) }).description === 'description: must be at most 300 characters on one line'
      && eq(D.validateSaveForm({ ...ok, description: null }), {}));
    check('refresh_prompt: 4,000 emoji pass (code points), 4,001 characters do not; blank is refused',
      eq(D.validateSaveForm({ ...ok, refresh_prompt: emoji.repeat(4000) }), {})
      && D.validateSaveForm({ ...ok, refresh_prompt: 'a'.repeat(4001) }).refresh_prompt === 'refresh_prompt: must be 1 to 4,000 characters'
      && D.validateSaveForm({ ...ok, refresh_prompt: ' \n ' }).refresh_prompt === D.RULES.prompt_length);
    check('refresh_prompt: CR and CRLF are line feeds; other controls are refused (after the length, as the server)',
      eq(D.validateSaveForm({ ...ok, refresh_prompt: 'a\r\nb\rc\td' }), {})
      && D.validateSaveForm({ ...ok, refresh_prompt: 'a\u0000b' }).refresh_prompt === 'refresh_prompt: control characters other than line feed and tab are not allowed'
      && D.validateSaveForm({ ...ok, refresh_prompt: `\u0001${'a'.repeat(4001)}` }).refresh_prompt === D.RULES.prompt_length
      && D.validateSaveForm({ ...ok, refresh_prompt: 'a\uD800b' }).refresh_prompt === D.RULES.prompt_control);
    check('stale_after_minutes: a whole number from 5 to 10,080',
      [5, 10080].every((n) => eq(D.validateSaveForm({ ...ok, stale_after_minutes: n }), {}))
      && [4, 10081, 7.5, '60', null].every((n) => D.validateSaveForm({ ...ok, stale_after_minutes: n }).stale_after_minutes === 'stale_after_minutes: must be a whole number from 5 to 10,080')
      && eq(D.validateSaveForm({ title: 'T', agent_ref: 'admin:a', refresh_prompt: 'p' }), {}));
    check('agent and refresh mode: fixed texts of the dialog', D.validateSaveForm({ ...ok, agent_ref: '' }).agent_ref === D.TEXTS.pick_agent
      && D.validateSaveForm({ ...ok, refresh_mode: 'hourly' }).refresh_mode === D.TEXTS.pick_mode);
    check('no refusal repeats the input', Object.values(D.validateSaveForm({ title: 'x'.repeat(200), agent_ref: '<i>', refresh_prompt: 'SECRET\u0000', refresh_mode: 'zz', stale_after_minutes: 1 })).every((t) => !t.includes('SECRET') && !t.includes('xxx') && !t.includes('<i>')));
    check('saveBody: the from-file body, the prompt with line feeds', eq(D.saveBody('f1', { ...ok, refresh_prompt: 'a\r\nb', description: 'ignored' }),
      { file_id: 'f1', title: 'Team', agent_ref: 'admin:a', refresh_prompt: 'a\nb', refresh_mode: 'manual', stale_after_minutes: 60 }));
  }

  console.log('\n== dashboards: refreshPromptFrom ==');
  {
    const messages = [
      { id: 'u1', role: 'user', content: 'first question' },
      { id: 'a1', role: 'assistant', content: '', parts: [{ type: 'file', file_id: 'old' }] },
      { id: 'u2', role: 'user', content: '  Show the team workload this week  ' },
      { id: 'a2', role: 'assistant', content: 'here', parts: [{ type: 'text', text: 'x' }, { type: 'file', file_id: 'f9' }] },
      { id: 'u3', role: 'user', content: 'later', files: [{ id: 'up1' }] },
    ];
    check('the user message right before the assistant message that carries the file', D.refreshPromptFrom(messages, 'f9') === 'Show the team workload this week'
      && D.refreshPromptFrom(messages, 'old') === 'first question');
    check('a user upload is no dashboard of an answer; an unknown file gives nothing', D.refreshPromptFrom(messages, 'up1') === '' && D.refreshPromptFrom(messages, 'nope') === '');
    check('an assistant file under `files` counts too', D.refreshPromptFrom([{ role: 'user', content: 'q' }, { role: 'assistant', files: [{ id: 'g1' }] }], 'g1') === 'q');
    check('no user message before it: nothing', D.refreshPromptFrom([{ role: 'assistant', parts: [{ type: 'file', file_id: 'f' }] }], 'f') === '');
    const emoji = '\u{1F600}';
    const cut = D.refreshPromptFrom([{ role: 'user', content: emoji.repeat(4100) }, { role: 'assistant', parts: [{ type: 'file', file_id: 'f' }] }], 'f');
    check('cut at 4,000 code points, never inside a pair', [...cut].length === 4000 && cut.length === 8000);
    check('not a list: nothing', D.refreshPromptFrom(null, 'f') === '');
    check('refersBack: a short or blank message', D.refersBack('') && D.refersBack('  ') && D.refersBack('make a dashboard') && D.refersBack(null));
    check('refersBack: a message that points back', D.refersBack('create me a dashboard for it') && D.refersBack('Please put them in a chart for me')
      && D.refersBack('now make a nice dashboard of that') && D.refersBack('Can you chart those, per month please?') && D.refersBack('Make a dashboard of the list above'));
    check('refersBack: a full request stands alone', !D.refersBack('Show the team workload this week') && !D.refersBack('Show our BTP spend per month')
      && !D.refersBack('List the mails that are unread in my inbox today') && !D.refersBack('Summarise those open orders by customer'));
  }

  console.log('\n== dashboards: api calls ==');
  {
    const api = await import('../static/chat/api.js');
    const calls = [];
    const saved = globalThis.fetch;
    globalThis.fetch = fakeFetch({
      'GET /my/dashboards': { body: [] },
      'GET /my/dashboards/agents': { body: [{ ref: 'admin:a', name: 'a', kind: 'admin', tier: 'basic' }] },
      'POST /my/dashboards/from-file': { status: 201, body: { id: 'd1' } },
      'DELETE /my/dashboards/d%2F1': { status: 204, body: null },
      'POST /my/dashboards/d1/refresh': { status: 202, body: { refreshing: true } },
    }, calls, null);
    try {
      await api.listDashboards();
      const agents = await api.dashboardAgents();
      await api.saveDashboardFromFile({ file_id: 'f1', agent_ref: 'admin:a', refresh_prompt: 'p' });
      await api.getDashboard('d/1');
      await api.patchDashboard('d1', { expected_updated_at: 't', title: 'T' });
      await api.deleteDashboard('d/1');
      const r = await api.refreshDashboard('d1');
      await api.dashboardStatus('d1');
      check('dashboards: the paths and methods of the contract', eq(calls.map((c) => `${c.method} ${c.path}`), [
        'GET /my/dashboards', 'GET /my/dashboards/agents', 'POST /my/dashboards/from-file', 'GET /my/dashboards/d%2F1',
        'PATCH /my/dashboards/d1', 'DELETE /my/dashboards/d%2F1', 'POST /my/dashboards/d1/refresh', 'GET /my/dashboards/d1/status']));
      check('dashboards: bodies sent as given; answers read', eq(calls[2].body, { file_id: 'f1', agent_ref: 'admin:a', refresh_prompt: 'p' })
        && eq(calls[4].body, { expected_updated_at: 't', title: 'T' }) && calls[6].body === undefined && r.refreshing === true && agents[0].ref === 'admin:a');
      check('dashboards: every call is marked as an AJAX call', calls.every((c) => c.headers['X-Requested-With'] === 'XMLHttpRequest'));
    } finally { globalThis.fetch = saved; }
  }

  await runRendererSections({ check, eq, D });
  await (await import('./webchat_dashboards_pages_ui.mjs')).runDashboardPageSections({ check, eq });
  await (await import('./webchat_dashboards_edit_ui.mjs')).runDashboardEditSections({ check, eq });
}

// ---------------------------------------------------------------- the widget renderers
// Markup a model could write into a title, a label, a value or a tag: it must
// stay text everywhere (no element, attribute or class is made from it).
const EVIL = '<img src=x onerror="globalThis.__pwned=1"><b>bold</b>';
const OPTS = { theme: 'light', width: 520, locale: 'en-US', timeZone: 'UTC' };

const RENDER_DATA = {
  totals: { open: 31, delta: -2, trend: [41, 38, 36, 31], hours: 142.5, share: 45, name: EVIL },
  people: [{ name: 'Ana', open: 7, done: 4 }, { name: EVIL, open: 9, done: 'x' }, { name: 'Chloé', open: null, done: 2 }],
  overdue: [
    { title: EVIL, owner: 'Ben', due: '2026-12-21', late: 3, progress: 60, cost: 1234.5, booked: 7.25 },
    { title: 'Review', owner: null, due: null, late: null, progress: null, cost: null, booked: null },
  ],
  blocked: [
    { title: 'Upgrade', owner: 'Dev', status: 'Blocked', reason: 'Waiting for review.' },
    { title: EVIL, owner: EVIL, status: EVIL, reason: EVIL },
    { title: 'Move', owner: 'Ana', status: 'toString', reason: null },
    { title: 'Mail', owner: 'Eli', status: 'Unknown tag', reason: null },
  ],
  meetings: [
    { start: '2026-12-24T09:00:00Z', end: '2026-12-24T10:00:00Z', title: 'Planning', kind: 'Planning', room: 'Room 2', who: ['Ana', 'Ben'] },
    { start: '2026-12-25', title: 'Holiday', kind: 'Off', room: null, who: null },
    { start: '2026-12-24T14:00:00Z', end: null, title: EVIL, kind: EVIL, room: EVIL, who: EVIL },
  ],
  summary: ['First line.', EVIL],
  empty: [],
};

const RENDER_LAYOUT = {
  version: 2, title: 'Team', widgets: [
    { id: 'k', type: 'kpi', title: EVIL, value: 'totals.open', format: 'number', delta: 'totals.delta', delta_label: EVIL, better: 'lower', trend: 'totals.trend', unit: EVIL },
    { id: 'h', type: 'kpi', title: 'Hours', value: 'totals.hours', format: 'hours' },
    { id: 'p', type: 'kpi', title: 'Share', value: 'totals.share', format: 'percent' },
    { id: 'n', type: 'kpi', title: 'Name', value: 'totals.name', format: 'text' },
    { id: 'b', type: 'bar', title: 'Per person', size: 2, items: 'people', x: 'name', x_label: EVIL, y: [{ label: EVIL, path: 'open' }, { label: 'Done', path: 'done' }], stacked: true, format: 'number', note: `${EVIL}\nsecond line` },
    { id: 'l', type: 'line', title: 'Line', items: 'people', x: 'name', y: [{ label: 'Open', path: 'open' }], format: 'number' },
    { id: 'a', type: 'area', title: 'Area', items: 'people', x: 'name', y: [{ label: 'Open', path: 'open' }], format: 'number' },
    { id: 'pi', type: 'pie', title: 'Pie', items: 'people', x: 'name', y: [{ label: 'Open', path: 'open' }], format: 'number' },
    { id: 's', type: 'scatter', title: 'Scatter', items: 'people', x: 'done', y: [{ label: 'Open', path: 'open' }], format: 'number' },
    { id: 't', type: 'table', title: 'Overdue', items: 'overdue', columns: [
      { label: EVIL, path: 'title', format: 'text' }, { label: 'Owner', path: 'owner', format: 'text' },
      { label: 'Due', path: 'due', format: 'date' }, { label: 'Late', path: 'late', format: 'number' },
      { label: 'Done', path: 'progress', format: 'percent' }, { label: 'Cost', path: 'cost', format: 'currency' },
      { label: 'Booked', path: 'booked', format: 'hours' }] },
    { id: 'li', type: 'list', title: 'Blocked', items: 'blocked', fields: { title: 'title', subtitle: 'owner', tag: 'status', detail: 'reason' },
      tag_colors: { Blocked: 'red', [EVIL]: 'green', toString: 'blue', Waiting: 'purple' } },
    { id: 'ag', type: 'agenda', title: 'Week', items: 'meetings', fields: { start: 'start', end: 'end', title: 'title', tag: 'kind', detail: 'room' },
      tag_colors: { Planning: 'green', Off: 'grey' }, expand: [{ label: 'Attendees', path: 'who' }, { label: EVIL, path: 'room' }] },
    { id: 'tx', type: 'text', title: 'Summary', value: 'summary' },
    { id: 'tl', type: 'text', title: 'Literal', text: `${EVIL}\nline two` },
    { id: 'hid', type: 'text', title: 'Hidden one', hidden: true, text: 'not shown' },
    { id: 'u', type: 'unsupported', title: EVIL },
    { id: 'e', type: 'table', title: 'Empty', items: 'empty', columns: [{ label: 'A', path: 'a', format: 'text' }] },
  ],
};

async function runRendererSections({ check, eq, D }) {
  const W = await import('../static/chat/render/dashboardWidgets.js');
  const byId = (id) => RENDER_LAYOUT.widgets.find((w) => w.id === id);
  const render = (id, data = RENDER_DATA, opts = OPTS) => W.renderWidget(byId(id), data, opts);
  const texts = (root, sel) => [...root.querySelectorAll(sel)].map((n) => n.textContent);
  // every element in the output is one the renderer chose: none named img / b / script
  const noMarkup = (root) => !root.querySelector('img, b, script, iframe, a[href^="javascript"]') && globalThis.__pwned === undefined;

  console.log('\n== dashboards: widget renderers, each type from data ==');
  {
    const k = render('k');
    check('kpi: the value, the delta with its label and the sparkline', k.querySelector('.kpi-number').textContent === '31'
      && k.querySelector('.kpi-delta-value').textContent === '−2' && k.querySelector('.kpi-delta-label').textContent === EVIL
      && !!k.querySelector('svg.kpi-spark') && k.querySelector('.kpi-delta').classList.contains('good'));
    check('kpi: the card is a section with its title as text', k.tagName === 'SECTION' && k.querySelector('.dash-card-title').textContent === EVIL && noMarkup(k));
    check('kpi: hours and percent formats', render('h').querySelector('.kpi-number').textContent === '142.5 h'
      && render('p').querySelector('.kpi-value').textContent.replace(/\s/g, '') === '45%');
    check('kpi: a text value stays text', render('n').querySelector('.kpi-number').textContent === EVIL && noMarkup(render('n')));

    for (const id of ['b', 'l', 'a', 'pi', 's']) {
      const c = render(id);
      check(`chart ${byId(id).type}: drawn as an SVG with a Table toggle`, !!c.querySelector('.chart svg') && c.querySelector('button.dash-toggle')?.textContent === 'Table');
    }
    const bar = render('b');
    check('bar: one stacked bar per number (2 open, 2 done; null and text are no bar)', bar.querySelectorAll('path.bar').length === 4, String(bar.querySelectorAll('path.bar').length));
    check('bar: the legend names the series as text; size 2 and the note', texts(bar, '.legend-name')[0] === EVIL && bar.classList.contains('size-2')
      && bar.querySelector('.dash-note').textContent === `${EVIL}\nsecond line` && noMarkup(bar));
    const toggle = bar.querySelector('button.dash-toggle');
    toggle.click();
    const tbl = bar.querySelector('table');
    check('the Table toggle shows the series as a table (x label first, labels as text, a repeated label told apart)', toggle.getAttribute('aria-pressed') === 'true' && !!tbl
      && eq(texts(tbl, 'th'), [`${EVIL} (2)`, EVIL, 'Done']) && texts(tbl, 'tbody tr:nth-child(2) td')[0] === EVIL && noMarkup(bar), JSON.stringify(texts(tbl, 'th')));
    check('the toggle has no attribute made from data', [...toggle.attributes].every((a) => !a.value.includes('<img')));
    toggle.click();
    check('the toggle switches back to the chart', !!bar.querySelector('.chart svg') && toggle.textContent === 'Table');

    {
      const bar2 = W.renderWidget({ id: 'b2', type: 'bar', title: 'Done per team', items: 'people', x: 'name', y: [{ label: 'Done', path: 'done' }] }, RENDER_DATA, OPTS);
      const svg = bar2.querySelector('.chart svg');
      const tg = bar2.querySelector('button.dash-toggle');
      check('chart: the accessible name carries the widget title (as in the viewer)', svg?.getAttribute('aria-label')?.startsWith('Bar chart: Done per team,'), svg?.getAttribute('aria-label'));
      check('chart: the toggle names its widget', tg.getAttribute('aria-label') === 'Show Done per team as a table');
      tg.click();
      check('chart: ... and says the other way once the table is shown', tg.getAttribute('aria-label') === 'Show Done per team as a chart' && tg.textContent === 'Chart');
      const untitled = W.renderWidget({ id: 'b3', type: 'bar', items: 'people', x: 'name', y: [{ label: 'Done', path: 'done' }] }, RENDER_DATA, OPTS);
      check('chart: no title: the card\'s fixed name', untitled.querySelector('.chart svg').getAttribute('aria-label').startsWith('Bar chart: Widget 1,')
        && untitled.querySelector('button.dash-toggle').getAttribute('aria-label') === 'Show Widget 1 as a table');
      const de = { ...OPTS, locale: 'de-DE' };
      const big = W.renderWidget({ id: 'kd', type: 'kpi', title: 'K', value: 'v', delta: 'd', format: 'number' }, { v: 1234.5, d: -2.5 }, de);
      check('kpi: the number and the delta follow the locale', big.querySelector('.kpi-number').textContent === '1.234,5'
        && big.querySelector('.kpi-delta-value').textContent === '−2,5' && big.querySelector('.kpi-delta').getAttribute('aria-label') === 'down −2,5', big.querySelector('.kpi-delta-value').textContent);
      const huge = W.renderWidget({ id: 'kh', type: 'kpi', title: 'K', value: 'v', format: 'number' }, { v: 1234567 }, OPTS);
      check('kpi: a large number in the compact form', huge.querySelector('.kpi-number').textContent === '1.2M');
    }
    const t = render('t');
    const head = texts(t, 'thead th');
    const row1 = texts(t, 'tbody tr:nth-child(1) td');
    const row2 = texts(t, 'tbody tr:nth-child(2) td');
    check('table: labels as headers, as text', head[0] === EVIL && head.length === 7 && noMarkup(t));
    check('table: every format in the cells', eq(row1, [EVIL, 'Ben', 'Dec 21, 2026', '3', '60%', '1,234.50', '7.25 h']), JSON.stringify(row1));
    check('table: a missing value is the en dash', row2.slice(1).every((c) => c === D.EMPTY), JSON.stringify(row2));
    check('table: numeric cells are right-aligned', t.querySelector('tbody tr:nth-child(1) td:nth-child(4)').classList.contains('num')
      && !t.querySelector('tbody tr:nth-child(1) td:nth-child(1)').classList.contains('num'));

    const li = render('li');
    const items = [...li.querySelectorAll('.dash-list-item')];
    check('list: one row per item with title, subtitle, tag and detail', items.length === 4 && items[0].querySelector('.dash-list-title').textContent === 'Upgrade'
      && items[0].querySelector('.dash-list-sub').textContent === 'Dev' && items[0].querySelector('.dash-tag').textContent === 'Blocked'
      && items[0].querySelector('.dash-list-detail').textContent === 'Waiting for review.');
    check('list: markup in every field stays text', items[1].querySelector('.dash-list-title').textContent === EVIL
      && items[1].querySelector('.dash-tag').textContent === EVIL && items[1].querySelector('.dash-list-detail').textContent === EVIL && noMarkup(li));
    check('list: no detail element for a null detail', !items[2].querySelector('.dash-list-detail'));

    const ag = render('ag');
    const days = [...ag.querySelectorAll('.dash-agenda-day')];
    check('agenda: one group per day, days in order', days.length === 2 && texts(ag, '.dash-agenda-date')[0] === 'Dec 24, 2026'
      && texts(ag, '.dash-agenda-date')[1] === 'Dec 25, 2026');
    const firstDay = [...days[0].querySelectorAll('.dash-agenda-item')];
    check('agenda: items by start time, time range and title', firstDay.length === 2 && firstDay[0].querySelector('.dash-agenda-title').textContent === 'Planning'
      && firstDay[0].querySelector('.dash-agenda-time').textContent.replace(/\u202f/g, ' ') === '9:00 AM – 10:00 AM'
      && firstDay[1].querySelector('.dash-agenda-title').textContent === EVIL && noMarkup(ag));
    check('agenda: a date-only start is all day', days[1].querySelector('.dash-agenda-time').textContent === W.WIDGET_TEXTS.all_day);
    const det = firstDay[0].querySelector('details');
    check('agenda: the details of an item are built on its first toggle, not up front', !!det && !det.querySelector('dl, dt'));
    det.open = true;
    det.dispatchEvent(new window.Event('toggle'));
    check('agenda: expand shows the labelled values (a list joined)', !!det && eq(texts(det, 'dt'), ['Attendees', EVIL]) && texts(det, 'dd')[0] === 'Ana, Ben'
      && texts(det, 'dd')[1] === 'Room 2');
    det.open = false;
    det.dispatchEvent(new window.Event('toggle'));
    det.open = true;
    det.dispatchEvent(new window.Event('toggle'));
    check('agenda: a second toggle does not build them twice', det.querySelectorAll('dl').length === 1);
    check('agenda: the detail line', firstDay[0].querySelector('.dash-agenda-detail').textContent === 'Room 2');

    const tx = render('tx');
    check('text: a list of strings, one paragraph each, as text', eq(texts(tx, '.dash-text'), ['First line.', EVIL]) && noMarkup(tx));
    const tl = render('tl');
    check('text: a literal keeps its line feed, as text', tl.querySelector('.dash-text').textContent === `${EVIL}\nline two` && noMarkup(tl));

    const u = render('u');
    check('unsupported: the fixed notice, the title as text', u.querySelector('.dash-unsupported').textContent === 'This widget cannot be shown in this version.'
      && u.querySelector('.dash-card-title').textContent === EVIL && noMarkup(u) && D.TEXTS.unsupported === 'This widget cannot be shown in this version.');
    check('an unknown type renders as unsupported, with no class made from the type', (() => {
      const x = W.renderWidget({ id: 'x', type: 'evil type', title: 'X' }, RENDER_DATA, OPTS);
      return !!x.querySelector('.dash-unsupported') && ![...x.classList].some((c) => c.includes('evil'));
    })());
    check('an empty list: No items', render('e').querySelector('.dash-empty').textContent === 'No items');
  }

  console.log('\n== dashboards: widget renderers, missing data ==');
  {
    const ok = [];
    for (const w of RENDER_LAYOUT.widgets) {
      try {
        const out = W.renderWidget(w, {}, OPTS);
        ok.push(out instanceof window.HTMLElement);
        W.renderWidget(w, null, OPTS);
        W.renderWidget(w, { people: 'not a list', overdue: [1, null, 'x'], blocked: [null], meetings: 5, summary: { a: 1 }, totals: [] }, OPTS);
      } catch (e) { ok.push(false); console.log(`    ${w.id}: ${e.message}`); }
    }
    check('every widget renders without throwing when its paths are missing or of another kind', ok.every(Boolean));
    check('a missing list renders No items', W.renderWidget(byId('t'), {}, OPTS).querySelector('.dash-empty').textContent === 'No items'
      && W.renderWidget(byId('b'), {}, OPTS).querySelector('.dash-empty').textContent === 'No items'
      && W.renderWidget(byId('ag'), {}, OPTS).querySelector('.dash-empty').textContent === 'No items'
      && W.renderWidget(byId('li'), {}, OPTS).querySelector('.dash-empty').textContent === 'No items');
    check('a missing kpi value is the en dash; a missing text too', W.renderWidget(byId('k'), {}, OPTS).querySelector('.kpi-number').textContent === D.EMPTY
      && W.renderWidget(byId('tx'), {}, OPTS).querySelector('.dash-text').textContent === D.EMPTY);
    check('a prototype key in data is not read', W.renderWidget({ id: 'z', type: 'kpi', title: 'Z', value: 'constructor', format: 'text' }, {}, OPTS)
      .querySelector('.kpi-number').textContent === D.EMPTY);
    check('not a widget: an unsupported card, never a throw', W.renderWidget(null, RENDER_DATA, OPTS).querySelector('.dash-unsupported') !== null);
  }

  console.log('\n== dashboards: tag colours ==');
  {
    const li = W.renderWidget(byId('li'), RENDER_DATA, OPTS);
    const tags = [...li.querySelectorAll('.dash-tag')];
    const colour = (n) => [...n.classList].filter((c) => c.startsWith('dash-tag-'));
    check('a mapped tag gets its colour class', eq(colour(tags[0]), ['dash-tag-red']));
    check('a tag mapped by a markup key gets the class of its fixed colour, nothing from the key', eq(colour(tags[1]), ['dash-tag-green']));
    check('a prototype name as tag gets the mapped class only from an own key', eq(colour(tags[2]), ['dash-tag-blue']));
    check('an unknown tag gets no colour class', eq(colour(tags[3]), []));
    const odd = W.renderWidget({ ...byId('li'), tag_colors: { Blocked: 'purple', Waiting: 'red' } }, RENDER_DATA, OPTS);
    check('an unknown colour gives no class (never one built from the value)', eq(colour(odd.querySelector('.dash-tag')), []) && !odd.querySelector('[class*="purple"]'));
    const protoTags = W.renderWidget({ ...byId('li'), tag_colors: { Blocked: 'constructor', Waiting: 'red' } }, RENDER_DATA, OPTS);
    const pt = [...protoTags.querySelectorAll('.dash-tag')];
    check('prototype names find nothing: a tag "toString" without an own key, a colour "constructor"', eq(colour(pt[0]), []) && eq(colour(pt[2]), []));
    check('the six classes of the contract', eq(Object.values(W.TAG_CLASSES).sort(), ['dash-tag-blue', 'dash-tag-green', 'dash-tag-grey', 'dash-tag-orange', 'dash-tag-red', 'dash-tag-yellow']));
    const css = (await import('node:fs')).readFileSync(new URL('../static/chat/dashboards.css', import.meta.url), 'utf8');
    check('dashboards.css styles the six tag classes', ['green', 'red', 'orange', 'blue', 'yellow', 'grey'].every((c) => css.includes(`.dash-tag-${c}`)));
    check('dashboards.css sets the tag colours for dark and the high-contrast skins', css.includes(':root[data-theme="dark"]')
      && css.includes('[data-skin="horizon-hcb"]') && css.includes('[data-skin="horizon-hcw"]'));
    const html = (await import('node:fs')).readFileSync(new URL('../templates/webchat.html', import.meta.url), 'utf8');
    check('the page links dashboards.css once', html.split('/static/chat/dashboards.css').length === 2);
  }

  console.log('\n== dashboards: the page helper ==');
  {
    const grid = W.renderWidgets(RENDER_LAYOUT, RENDER_DATA, OPTS);
    const titles = texts(grid, '.dash-card-title');
    check('hidden widgets are not rendered; the others in layout order', !titles.includes('Hidden one') && titles.length === RENDER_LAYOUT.widgets.length - 1
      && titles[0] === EVIL && titles[titles.length - 1] === 'Empty');
    check('the grid carries the widget ids for the page, not in the DOM', grid.classList.contains('dash-grid') && eq(grid._cards.map((c) => c.id).slice(0, 2), ['k', 'h'])
      && !grid.querySelector('#k, #h, #t, [data-id], [data-widget]'));
    const fill = (g) => g.querySelector('.dash-bar path.bar').getAttribute('fill');
    const before = fill(grid);
    grid.setTheme('dark');
    const { CHART_PALETTE } = await import('../static/chat/render/charts.js');
    check('setTheme re-renders the charts in the other palette', before === CHART_PALETTE.light[0] && fill(grid) === CHART_PALETTE.dark[0]);
    const none = W.renderWidgets({ widgets: [{ id: 'a', type: 'text', title: 'A', text: 'x', hidden: true }] }, {}, OPTS);
    check('every widget hidden: a fixed notice', none.textContent === W.WIDGET_TEXTS.all_hidden);
    check('not a layout: a fixed notice, never a throw', W.renderWidgets(null, null, OPTS).textContent === W.WIDGET_TEXTS.all_hidden);
    check('the whole page: no element made from data', noMarkup(grid));
  }
}
