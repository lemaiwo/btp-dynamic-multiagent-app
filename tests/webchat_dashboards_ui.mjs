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
    const d = (o) => ({ refresh_mode: 'on_open', stale_after_minutes: 60, refreshing: false, snapshot: { id: 's', created_at: '2026-12-24T10:30:00Z', data: {} }, ...o });
    check('on open and older than the limit: stale', D.isStale(d({}), now) === true);
    check('within the limit: not stale', D.isStale(d({ stale_after_minutes: 120 }), now) === false);
    check('manual: never stale', D.isStale(d({ refresh_mode: 'manual' }), now) === false);
    check('no snapshot: stale', D.isStale(d({ snapshot: null }), now) === true);
    check('shouldRefreshOnOpen: not while a refresh runs', D.shouldRefreshOnOpen(d({}), now) === true && D.shouldRefreshOnOpen(d({ refreshing: true }), now) === false);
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
    check('refresh_prompt: CR and CRLF are line feeds; other controls are refused first',
      eq(D.validateSaveForm({ ...ok, refresh_prompt: 'a\r\nb\rc\td' }), {})
      && D.validateSaveForm({ ...ok, refresh_prompt: 'a\u0000b' }).refresh_prompt === 'refresh_prompt: control characters other than line feed and tab are not allowed'
      && D.validateSaveForm({ ...ok, refresh_prompt: `\u0001${'a'.repeat(4001)}` }).refresh_prompt === D.RULES.prompt_control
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
}
