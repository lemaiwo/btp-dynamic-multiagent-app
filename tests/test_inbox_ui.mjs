// Unit tests of the inbox page (static/inbox/) in jsdom.
// Run:  node tests/test_inbox_ui.mjs
import { JSDOM } from 'jsdom';

let failed = 0;
const check = (label, cond, detail = '') => {
  if (cond) console.log(`  PASS  ${label}`);
  else { failed++; console.log(`  FAIL  ${label}   ${detail}`); }
};
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

const dom = new JSDOM('<!doctype html><html><body><main id="inbox"></main></body></html>', { url: 'http://127.0.0.1:7935/inbox' });
globalThis.window = dom.window;
globalThis.document = dom.window.document;
Object.defineProperty(globalThis, 'navigator', { value: dom.window.navigator, configurable: true });
globalThis.localStorage = dom.window.localStorage;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.HTMLElement = dom.window.HTMLElement;
globalThis.Event = dom.window.Event;

// visibility under test control (jsdom reports `prerender`)
let visibility = 'prerender';
Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
const setVisibility = (v) => { visibility = v; document.dispatchEvent(new dom.window.Event('visibilitychange')); };

const I = await import('../static/inbox/inbox.js');
const api = await import('../static/inbox/api.js');
const { createInboxPage } = await import('../static/inbox/page.js');

const offset = () => 60; // UTC+1
const now = () => new Date('2026-12-19T10:00:00Z');

// ---------------------------------------------------------------- wording and checks
console.log('\n== wording ==');
{
  check('kind: Approval / Input', I.kindLabel('approval') === 'Approval' && I.kindLabel('input') === 'Input' && I.kindLabel('x') === 'Item');
  check('status per kind', I.statusLabel('approved', 'approval') === 'Approved' && I.statusLabel('rejected', 'approval') === 'Rejected'
    && I.statusLabel('approved', 'input') === 'Answered' && I.statusLabel('rejected', 'input') === 'Declined'
    && I.statusLabel('expired', 'input') === 'Expired' && I.statusLabel('waiting', 'approval') === 'Waiting' && I.statusLabel('<b>', 'approval') === 'Unknown');
  check('place: the item, else Main line', I.placeOf({ item_title: 'PR 12' }) === 'PR 12' && I.placeOf({ item_title: null }) === 'Main line' && I.placeOf({ item_title: '' }) === 'Main line');
  const w = { status: 'waiting', created_at: '2026-12-19T08:05:00+00:00', expires_at: '2026-12-24T06:30:00+00:00' };
  check('waiting since, in local time', I.waitingText(w, { now: now(), offset }) === 'Waiting since today at 09:05');
  check('expires, in local time', I.expiresText(w, { now: now(), offset }) === 'Expires Thu 24 Dec at 07:30');
  check('expires tomorrow is lower case', I.expiresText({ ...w, expires_at: '2026-12-20T08:00:00Z' }, { now: now(), offset }) === 'Expires tomorrow at 09:00');
  check('no expiry', I.expiresText({ ...w, expires_at: null }, { now: now(), offset }) === 'Does not expire');
  check('an expiry already passed', I.expiresText({ ...w, expires_at: '2026-12-19T07:00:00Z' }, { now: now(), offset }) === 'Expired today at 08:00');
  const d = { kind: 'input', status: 'approved', decided_by: 'ann@example.com', decided_at: '2026-12-18T15:00:00Z' };
  check('decided: status, by whom, when', I.decidedText(d, { now: now(), offset }) === 'Answered by ann@example.com · yesterday at 16:00');
  check('expired without a decider', I.decidedText({ kind: 'approval', status: 'expired', decided_by: null, decided_at: '2026-12-18T15:00:00Z' }, { now: now(), offset }) === 'Expired · yesterday at 16:00');
  check('done texts', I.doneText('approve') === 'Approved.' && I.doneText('reject', 'approval') === 'Rejected.' && I.doneText('answer') === 'Answer sent.' && I.doneText('reject', 'input') === 'Declined.');
}

console.log('\n== checks ==');
{
  check('note: empty is fine', I.checkNote('') === '' && I.checkNote(undefined) === '');
  check('note: 2,000 code points are fine, 2,001 are not (counted as code points)',
    I.checkNote('\u{1F600}'.repeat(2000)) === '' && I.checkNote('\u{1F600}'.repeat(2001)) === I.TEXTS.note_long && I.checkNote('x'.repeat(2001)) === I.TEXTS.note_long);
  check('note: line feeds and tabs pass, other control characters and CR do not',
    I.checkNote('a\n\tb') === '' && I.checkNote('a\u0007b') === I.TEXTS.note_control && I.checkNote('a\rb') === I.TEXTS.note_control);
  check('note: a lone surrogate is refused', I.checkNote('a\uD800b') === I.TEXTS.note_control);
  check('answer: blank is refused', I.checkAnswer('') === I.TEXTS.answer_empty && I.checkAnswer('  \n ') === I.TEXTS.answer_empty);
  check('answer: 20,000 code points after trimming, not 20,001',
    I.checkAnswer(` ${'\u{1F600}'.repeat(20000)} `) === '' && I.checkAnswer('x'.repeat(20001)) === I.TEXTS.answer_long);
  check('answer: control and format characters refused, line feeds and tabs kept',
    I.checkAnswer('a\n\tb') === '' && I.checkAnswer('a\u0000b') === I.TEXTS.answer_control && I.checkAnswer('a\u200Bb') === I.TEXTS.answer_control
    && I.checkAnswer('a\u2028b') === I.TEXTS.answer_control && I.checkAnswer('a\rb') === I.TEXTS.answer_control);
  check('body: approve with a note as typed', eq(I.decisionBody('approve', { note: ' ok \n' }), { decision: 'approve', note: ' ok \n' }));
  check('body: a blank note is left out', eq(I.decisionBody('reject', { note: '  ' }), { decision: 'reject' }));
  check('body: answer is trimmed, never sent with another decision',
    eq(I.decisionBody('answer', { answer: '  4711\n' }), { decision: 'answer', answer: '4711' })
    && eq(I.decisionBody('reject', { answer: 'x' }), { decision: 'reject' }));
  check('contextOf: the text after the question of an input', I.contextOf({ kind: 'input', question: 'Which?', text: 'Which?\n\n## From a\nrows' }) === '## From a\nrows'
    && I.contextOf({ kind: 'input', question: 'Which?', text: 'Which?' }) === ''
    && I.contextOf({ kind: 'approval', question: null, text: 'All of it' }) === 'All of it');
}

// ---------------------------------------------------------------- the API helper
console.log('\n== api ==');
const calls = [];
const answers = {}; // "METHOD path" -> {status, body} | function
let waiting = [];
let decided = [];
const items = {};
const deferred = {}; // "METHOD path" -> promise to await before answering
globalThis.fetch = async (url, init = {}) => {
  const method = init.method || 'GET';
  const path = String(url);
  calls.push({ method, path, body: init.body ? JSON.parse(init.body) : undefined, headers: init.headers || {} });
  const key = `${method} ${path}`;
  if (deferred[key]) await deferred[key];
  let status = 200;
  let body;
  if (answers[key]) ({ status, body } = typeof answers[key] === 'function' ? answers[key]() : answers[key]);
  else if (key === 'GET /inbox/api/items?status=waiting') body = waiting;
  else if (key === 'GET /inbox/api/items?status=decided') body = decided;
  else if (key === 'GET /inbox/api/count') body = { waiting: waiting.length };
  else if (key.startsWith('GET /inbox/api/items/')) {
    const id = decodeURIComponent(path.split('/').pop());
    if (items[id]) body = items[id];
    else { status = 404; body = { detail: 'Approval not found' }; }
  } else body = {};
  return { ok: status < 300, status, headers: { get: () => 'application/json' }, json: async () => body, text: async () => JSON.stringify(body) };
};
{
  await api.listItems('decided');
  items['a/b'] = { id: 'a/b' };
  await api.getItem('a/b');
  delete items['a/b'];
  await api.decide('a1', { decision: 'approve' });
  await api.getCount();
  check('paths under /inbox/api, the id encoded',
    eq(calls.map((c) => `${c.method} ${c.path}`), ['GET /inbox/api/items?status=decided', 'GET /inbox/api/items/a%2Fb', 'POST /inbox/api/items/a1/decision', 'GET /inbox/api/count']));
  check('every call sends X-Requested-With', calls.every((c) => c.headers['X-Requested-With'] === 'XMLHttpRequest'));
  check('the decision is JSON', calls[2].headers['Content-Type'] === 'application/json' && eq(calls[2].body, { decision: 'approve' }));
  let err = null;
  try { await api.getItem('nope'); } catch (e) { err = e; }
  check('a refusal throws with status and the server text', err && err.status === 404 && err.detail === 'Approval not found');
}

// ---------------------------------------------------------------- the page
console.log('\n== the page ==');
const approval = (over = {}) => ({
  id: 'a1', kind: 'approval', title: 'Release the payment run', workflow_name: 'Payments', item_title: null, status: 'waiting',
  created_at: '2026-12-19T08:05:00+00:00', expires_at: '2026-12-24T06:30:00+00:00', decided_by: null, decided_at: null, resume_status: null, ...over,
});
const input = (over = {}) => ({
  id: 'i1', kind: 'input', title: 'Cost centre', workflow_name: 'Invoices', item_title: 'Invoice 4711', status: 'waiting',
  created_at: '2026-12-19T09:00:00+00:00', expires_at: null, decided_by: null, decided_at: null, resume_status: null, ...over,
});
const detailOf = (row, over = {}) => ({
  ...row,
  text: row.kind === 'input' ? 'Which cost centre?\n\n## From fetch\nInvoice 4711, 1,200 EUR' : 'The run pays 14 invoices.\n<script>alert(1)</script>',
  question: row.kind === 'input' ? 'Which cost centre?' : null,
  note: null, answer: null, ...over,
});
waiting = [approval(), input()];
items.a1 = detailOf(approval());
items.i1 = detailOf(input());

const root = document.getElementById('inbox');
const notes = [];
let unauthorized = 0;
const page = createInboxPage(root, { notify: (t, k) => notes.push([t, k || 'info']), now, offset, pollMs: 60, onUnauthorized: () => { unauthorized++; } });
calls.length = 0;
page.start();
await tick();
const rows = () => [...root.querySelectorAll('li.inbox-row')];
const tab = (t) => root.querySelector(`button.tab[data-tab="${t}"]`);
const detail = () => root.querySelector('.inbox-detail');
const q = (sel) => detail().querySelector(sel);
const buttons = () => [...detail().querySelectorAll('button.decide')];
{
  check('load: GET the waiting items and the count, with X-Requested-With',
    calls.some((c) => c.path === '/inbox/api/items?status=waiting') && calls.some((c) => c.path === '/inbox/api/count')
    && calls.every((c) => c.headers['X-Requested-With'] === 'XMLHttpRequest'));
  check('Waiting is the default tab, with its count', tab('waiting').getAttribute('aria-selected') === 'true' && tab('waiting').textContent === 'Waiting2'
    && tab('waiting').querySelector('.tab-count').textContent === '2' && tab('decided').getAttribute('aria-selected') === 'false');
  const r0 = rows()[0];
  check('row: kind tag, title, workflow and Main line', r0.querySelector('.kind-tag').textContent === 'Approval' && r0.querySelector('.inbox-title').textContent === 'Release the payment run'
    && r0.querySelector('.inbox-where').textContent === 'Payments · Main line');
  check('row: waiting since and expires in local time', r0.querySelector('.inbox-when').textContent === 'Waiting since today at 09:05'
    && r0.querySelector('.inbox-expires').textContent === 'Expires Thu 24 Dec at 07:30');
  check('row: an input names its item', rows()[1].querySelector('.kind-tag').textContent === 'Input' && rows()[1].querySelector('.inbox-where').textContent === 'Invoices · Invoice 4711'
    && rows()[1].querySelector('.inbox-expires').textContent === 'Does not expire');
  check('nothing selected: the detail asks to pick one', q('.detail-empty').textContent === I.TEXTS.pick && !root.classList.contains('showing-detail'));
}

// server strings are text
{
  waiting = [approval({ title: '<img src=x onerror=alert(1)>', workflow_name: '<b>wf</b>' })];
  await page.load();
  check('titles from the server are text, never markup', !root.querySelector('.inbox-list img') && !root.querySelector('.inbox-list b')
    && rows()[0].querySelector('.inbox-title').textContent.startsWith('<img'));
  waiting = [];
  await page.load();
  check('empty: "Nothing is waiting for you."', root.querySelector('.inbox-empty').textContent === 'Nothing is waiting for you.' && !rows().length
    && tab('waiting').querySelector('.tab-count').textContent === '0');
  waiting = [approval(), input()];
  await page.load();
}

// an approval
{
  calls.length = 0;
  rows()[0].querySelector('button').click();
  await tick();
  check('select: GET /inbox/api/items/a1', calls.some((c) => c.path === '/inbox/api/items/a1'));
  check('narrow screens: the detail is shown with a Back button', root.classList.contains('showing-detail') && q('button.inbox-back'));
  check('the selected row is marked', rows()[0].classList.contains('active') && rows()[0].querySelector('button').getAttribute('aria-current') === 'true');
  check('the text is plain text in a scrollable block', q('.detail-text').textContent === items.a1.text && !q('.detail-text script') && q('.detail-text').tagName === 'PRE');
  check('approval: Approve and Reject, no answer box, no question', eq(buttons().map((b) => b.textContent), ['Approve', 'Reject']) && !q('textarea.detail-answer') && !q('.detail-question'));
  check('no default button: no form, every button type=button, none primary or autofocused',
    !detail().querySelector('form') && buttons().every((b) => b.type === 'button' && !b.classList.contains('primary') && !b.autofocus) && document.activeElement?.classList?.contains('decide') !== true);
  const note = q('textarea.detail-note');
  check('the note has no maxlength attribute', note && !note.hasAttribute('maxlength'));
  note.value = 'x'.repeat(2001);
  calls.length = 0;
  buttons()[0].click();
  await tick();
  check('a note over 2,000 is refused with a fixed text, nothing sent', q('.note-error').textContent === I.TEXTS.note_long && !q('.note-error').hidden && !calls.some((c) => c.method === 'POST'));

  // a typed note survives a list refresh
  note.value = 'Checked the totals.';
  await page.load();
  check('a typed note survives a refresh of the list', q('textarea.detail-note') === note && note.value === 'Checked the totals.');

  // approve: buttons disabled while it is sent
  let release;
  deferred['POST /inbox/api/items/a1/decision'] = new Promise((r) => { release = r; });
  answers['POST /inbox/api/items/a1/decision'] = { status: 200, body: detailOf(approval({ status: 'approved', decided_by: 'me@example.com', decided_at: '2026-12-19T09:59:00Z', resume_status: 'running' }), { note: 'Checked the totals.' }) };
  calls.length = 0;
  buttons()[0].click();
  await tick(5);
  check('buttons are disabled while the decision is sent', buttons().length === 2 && buttons().every((b) => b.disabled));
  const post = calls.find((c) => c.method === 'POST');
  check('Approve: POST {decision: approve, note}', post && post.path === '/inbox/api/items/a1/decision' && eq(post.body, { decision: 'approve', note: 'Checked the totals.' }));
  waiting = [input()];
  release();
  delete deferred['POST /inbox/api/items/a1/decision'];
  await tick();
  check('after the decision: a toast, the list reloaded', notes.some(([t]) => t === 'Approved.') && calls.filter((c) => c.path === '/inbox/api/items?status=waiting').length >= 1 && rows().length === 1);
  check('after the decision: the item read-only with status, by whom and the note', !buttons().length && !q('textarea')
    && q('.detail-status').textContent === 'Approved by me@example.com · today at 10:59' && q('.detail-note-view').textContent === 'Checked the totals.');
  delete answers['POST /inbox/api/items/a1/decision'];
}

// reject an approval without a note
{
  waiting = [approval({ id: 'a2' }), input()];
  items.a2 = detailOf(approval({ id: 'a2' }));
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  answers['POST /inbox/api/items/a2/decision'] = { status: 200, body: detailOf(approval({ id: 'a2', status: 'rejected', decided_by: 'me', decided_at: '2026-12-19T09:59:00Z' })) };
  calls.length = 0;
  buttons()[1].click();
  await tick();
  check('Reject without a note: POST {decision: reject}', eq(calls.find((c) => c.method === 'POST')?.body, { decision: 'reject' }) && notes.some(([t]) => t === 'Rejected.'));
  delete answers['POST /inbox/api/items/a2/decision'];
}

// 409 and 422
{
  waiting = [approval({ id: 'a3' })];
  items.a3 = detailOf(approval({ id: 'a3' }));
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  answers['POST /inbox/api/items/a3/decision'] = { status: 422, body: { detail: 'note: must not hold control characters other than line feeds and tabs' } };
  buttons()[0].click();
  await tick();
  check('422: the server text in the pane, the buttons enabled again', q('.detail-error').textContent === 'note: must not hold control characters other than line feeds and tabs'
    && !q('.detail-error').hidden && buttons().every((b) => !b.disabled));
  answers['POST /inbox/api/items/a3/decision'] = { status: 409, body: { detail: 'This approval was already decided.' } };
  items.a3 = detailOf(approval({ id: 'a3', status: 'approved', decided_by: 'bob', decided_at: '2026-12-19T09:30:00Z' }));
  waiting = [];
  calls.length = 0;
  buttons()[0].click();
  await tick();
  check('409: the server text is shown', q('.detail-error').textContent === 'This approval was already decided.' && !q('.detail-error').hidden);
  check('409: the list is reloaded', calls.some((c) => c.path === '/inbox/api/items?status=waiting') && !rows().length);
  check('409: the item is shown as it is now, read-only', !buttons().length && q('.detail-status').textContent.startsWith('Approved by bob'));
  delete answers['POST /inbox/api/items/a3/decision'];
}

// an input
{
  waiting = [input()];
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  check('input: the question, the context after it, the answer box', q('.detail-question').textContent === 'Which cost centre?'
    && q('.detail-text').textContent === '## From fetch\nInvoice 4711, 1,200 EUR' && q('textarea.detail-answer') && !q('textarea.detail-answer').hasAttribute('maxlength'));
  check('input: Send answer and Decline', eq(buttons().map((b) => b.textContent), ['Send answer', 'Decline']));
  calls.length = 0;
  buttons()[0].click();
  await tick();
  check('a blank answer is refused, nothing sent', q('.answer-error').textContent === I.TEXTS.answer_empty && !calls.some((c) => c.method === 'POST'));
  q('textarea.detail-answer').value = 'x'.repeat(20001);
  buttons()[0].click();
  await tick();
  check('an answer over 20,000 is refused', q('.answer-error').textContent === I.TEXTS.answer_long && !calls.some((c) => c.method === 'POST'));
  q('textarea.detail-answer').value = '4711\n';
  answers['POST /inbox/api/items/i1/decision'] = { status: 200, body: detailOf(input({ status: 'approved', decided_by: 'me', decided_at: '2026-12-19T09:59:00Z' }), { answer: '4711' }) };
  buttons()[0].click();
  await tick();
  check('Send answer: POST {decision: answer, answer}', eq(calls.find((c) => c.method === 'POST')?.body, { decision: 'answer', answer: '4711' }) && notes.some(([t]) => t === 'Answer sent.'));
  check('answered: read-only with the answer', q('.detail-answer-view').textContent === '4711' && q('.detail-status').textContent.startsWith('Answered by me'));
  // decline
  waiting = [input({ id: 'i2' })];
  items.i2 = detailOf(input({ id: 'i2' }));
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  q('textarea.detail-answer').value = 'typed but declined';
  answers['POST /inbox/api/items/i2/decision'] = { status: 200, body: detailOf(input({ id: 'i2', status: 'rejected', decided_by: 'me', decided_at: '2026-12-19T09:59:00Z' })) };
  calls.length = 0;
  buttons()[1].click();
  await tick();
  check('Decline: POST {decision: reject}, no answer', eq(calls.find((c) => c.method === 'POST')?.body, { decision: 'reject' }) && notes.some(([t]) => t === 'Declined.'));

  // 409 on an input item: the input's own texts, shown as the server sends them
  waiting = [input({ id: 'i3' })];
  items.i3 = detailOf(input({ id: 'i3' }));
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  q('textarea.detail-answer').value = '4711';
  answers['POST /inbox/api/items/i3/decision'] = { status: 409, body: { detail: 'This request was already answered or declined.' } };
  items.i3 = detailOf(input({ id: 'i3', status: 'approved', decided_by: 'carla', decided_at: '2026-12-19T09:40:00Z' }), { answer: '4712' });
  waiting = [];
  calls.length = 0;
  buttons()[0].click();
  await tick();
  check('409 on an input: "This request was already answered or declined.", the list reloaded',
    q('.detail-error').textContent === 'This request was already answered or declined.' && !q('.detail-error').hidden
    && calls.some((c) => c.path === '/inbox/api/items?status=waiting') && !rows().length);
  check('409 on an input: read-only with the other person\'s answer', !buttons().length && q('.detail-status').textContent.startsWith('Answered by carla')
    && q('.detail-answer-view').textContent === '4712');
  check('409 on an input: no approval wording anywhere in the pane', !/approval/i.test(detail().textContent));
  delete answers['POST /inbox/api/items/i3/decision'];

  waiting = [input({ id: 'i4', expires_at: '2026-12-19T08:00:00Z' })];
  items.i4 = detailOf(input({ id: 'i4', expires_at: '2026-12-19T08:00:00Z' }));
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  answers['POST /inbox/api/items/i4/decision'] = { status: 409, body: { detail: 'This request has expired.' } };
  items.i4 = detailOf(input({ id: 'i4', status: 'expired', expires_at: '2026-12-19T08:00:00Z', decided_at: '2026-12-19T09:59:00Z' }));
  waiting = [];
  buttons()[1].click();
  await tick();
  check('409 on an expired input: "This request has expired.", read-only "Expired"',
    q('.detail-error').textContent === 'This request has expired.' && !buttons().length && q('.detail-status').textContent.startsWith('Expired')
    && !/approval/i.test(detail().textContent));
  delete answers['POST /inbox/api/items/i4/decision'];
}

// Back on a narrow screen
{
  waiting = [input()];
  await page.load();
  rows()[0].querySelector('button').click();
  await tick();
  q('button.inbox-back').click();
  check('Back returns to the list', !root.classList.contains('showing-detail'));
}

// the Decided tab
{
  decided = [approval({ id: 'd1', status: 'approved', decided_by: 'ann', decided_at: '2026-12-18T15:00:00Z' }), input({ id: 'd2', status: 'rejected', decided_by: 'bob', decided_at: '2026-12-18T16:00:00Z' })];
  items.d1 = detailOf(decided[0], { note: 'Fine by me.' });
  calls.length = 0;
  tab('decided').click();
  await tick();
  check('Decided: GET ?status=decided, the tab selected', calls.some((c) => c.path === '/inbox/api/items?status=decided') && tab('decided').getAttribute('aria-selected') === 'true');
  check('Decided rows: status, by whom, when', rows()[0].querySelector('.inbox-when').textContent === 'Approved by ann · yesterday at 16:00'
    && rows()[1].querySelector('.inbox-when').textContent === 'Declined by bob · yesterday at 17:00');
  check('the waiting count stays on its tab', tab('waiting').querySelector('.tab-count').textContent === '1');
  rows()[0].querySelector('button').click();
  await tick();
  check('a decided item opens read-only with status and note', !buttons().length && !q('textarea') && q('.detail-note-view').textContent === 'Fine by me.'
    && q('.detail-status').textContent === 'Approved by ann · yesterday at 16:00');
  decided = [];
  await page.load();
  check('Decided empty state', root.querySelector('.inbox-empty').textContent === I.TEXTS.empty_decided);
  tab('waiting').click();
  await tick();
}

// polling: every pollMs while visible, never while hidden
{
  let polls = 0;
  answers['GET /inbox/api/items?status=waiting'] = () => { polls++; return { status: 200, body: waiting }; };
  await tick(200);
  check('polls while the page is visible', polls >= 2, String(polls));
  setVisibility('hidden');
  const seen = polls;
  await tick(200);
  check('no poll while hidden', polls === seen, `${seen} -> ${polls}`);
  setVisibility('visible');
  await tick(10);
  check('visible again: read at once', polls === seen + 1, `${seen} -> ${polls}`);
  await tick(150);
  check('and polling resumes', polls >= seen + 2);
  // a 403 stops it with the fixed text
  answers['GET /inbox/api/items?status=waiting'] = () => { polls++; return { status: 403, body: { detail: 'Approver scope required' } }; };
  await tick(100);
  const at403 = polls;
  await tick(200);
  check('403: the fixed role text, polling stopped', root.querySelector('.inbox-message').textContent === 'You need the Agent Approver role to use the inbox.'
    && !root.querySelector('.inbox-message').hidden && polls === at403);
  page.stop();
}

// a 401 stops polling and reports it
{
  root.replaceChildren();
  let polls = 0;
  answers['GET /inbox/api/items?status=waiting'] = () => { polls++; return { status: 401, body: { detail: 'Missing bearer token' } }; };
  const { setUnauthorizedHandler } = await import('../static/chat/api.js');
  let banner = 0;
  setUnauthorizedHandler(() => { banner++; });
  const p2 = createInboxPage(root, { notify: () => {}, now, offset, pollMs: 40 });
  p2.start();
  await tick(200);
  check('401: one read, then no more polls; the session handler is called', polls === 1 && banner >= 1, `${polls} ${banner}`);
  p2.stop();
  delete answers['GET /inbox/api/items?status=waiting'];
}

// the theme menu shared with the web chat
console.log('\n== theme menu ==');
{
  const { createThemeMenu } = await import('../static/chat/render/themeMenu.js');
  const T = await import('../static/chat/theme.js');
  localStorage.removeItem('chat.theme');
  const btn = document.createElement('button');
  const menu = document.createElement('div');
  menu.hidden = true;
  document.body.append(btn, menu);
  createThemeMenu(btn, menu);
  const items2 = [...document.body.querySelectorAll('[data-theme-id]')];
  check('one item per theme', items2.length === T.THEMES.length);
  btn.click();
  check('the button opens the menu', !menu.hidden && btn.getAttribute('aria-expanded') === 'true');
  items2.find((b) => b.dataset.themeId === 'horizon-dark').click();
  check('picking Evening Horizon sets the skin and closes the menu', document.documentElement.dataset.skin === 'horizon-dark' && menu.hidden
    && localStorage.getItem('chat.theme') === 'horizon-dark' && btn.getAttribute('aria-label') === 'Theme: Evening Horizon');
  T.setTheme('system');
}

// the template
console.log('\n== template ==');
{
  const fs = await import('node:fs');
  const html = fs.readFileSync(new URL('../templates/inbox.html', import.meta.url), 'utf8');
  check('template: the icon, the chat stylesheet and its own, the module, the mount',
    html.includes('/static/agent-icon.svg') && html.includes('/static/chat/styles.css') && html.includes('/static/inbox/inbox.css')
    && html.includes('<script type="module" src="/static/inbox/app.js">') && html.includes('<main id="inbox"'));
  check('template: a link back to the chat, nothing from a CDN', html.includes('href="/chat"') && !/https?:\/\//.test(html.replace(/http:\/\/www\.w3\.org\/2000\/svg/g, '')));
  const css = fs.readFileSync(new URL('../static/inbox/inbox.css', import.meta.url), 'utf8');
  check('inbox.css: no colour literals, only the theme variables', !/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/.test(css));
}

console.log(failed ? `\n${failed} FAILED` : '\nall passed');
process.exit(failed ? 1 : 0);
