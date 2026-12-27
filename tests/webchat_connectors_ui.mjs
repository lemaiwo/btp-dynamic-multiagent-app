// The connector sections of the web chat suite (static/chat/connectors.js,
// connectorSignin.js, render/connectors.js, render/confirmCard.js, the
// `confirm` and `connector` parts of an answer, the agent editor's Connectors
// field, the sidebar link). Imported and run by tests/test_webchat_ui.mjs,
// which owns the jsdom window. Demo data only.

import { fakeFetch } from './webchat_channels_ui.mjs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const CID = 'conv-1';
const CARD_ID = '0f3a9c2e-1b2d-4c5e-8f90-a1b2c3d4e5f6';

function mailCard(over = {}) {
  return {
    id: CARD_ID, connector: { id: 'k1', name: 'Work mail', type: 'outlook_mail' }, action: 'mail_send', title: 'Send mail',
    account: 'alice@example.test',
    fields: [{ label: 'To', value: ['bob@example.test', 'carol@example.test'] }, { label: 'Subject', value: 'Quarterly numbers' }],
    body: 'Hello Bob,\n\n<b>not bold</b> and **not markdown**.\n' + 'A long line. '.repeat(300),
    status: 'pending', outcome: null, created_at: '2026-12-24T09:00:00Z', expires_at: '2099-01-01T00:00:00Z', decided_at: '', digest: 'd1',
    ...over,
  };
}

function items() {
  return {
    limits: { enabled: 10 },
    connectors: [
      { id: 'k1', slug: 'work_mail', type: 'outlook_mail', name: 'Work mail', description: 'Your Outlook mailbox', audience: 'everyone', kind: 'personal', enabled: true, status: 'needs_sign_in', account: null, shares_sign_in: ['k2'] },
      { id: 'k2', slug: 'calendar', type: 'outlook_calendar', name: 'Calendar', description: '', audience: 'everyone', kind: 'personal', enabled: true, status: 'connected', account: 'alice@example.test', shares_sign_in: ['k1'] },
      { id: 'k3', slug: 'tickets', type: 'mcp', name: 'Tickets', description: 'Example tickets', audience: 'everyone', kind: 'shared', enabled: true, status: 'shared', account: null, shares_sign_in: [] },
      { id: 'k4', slug: 'gmail', type: 'gmail', name: 'Gmail', description: '', audience: 'advanced', kind: 'personal', enabled: false, status: 'not_enabled', account: null, shares_sign_in: [] },
      { id: 'k5', slug: 'gmail2', type: 'gmail', name: 'Old mail', description: '', audience: 'everyone', kind: 'personal', enabled: true, status: 'sign_in_expired', account: 'ignored', shares_sign_in: [] },
    ],
  };
}

export async function runConnectorSections({ check, eq, dom }) {
  const C = await import('../static/chat/connectors.js');
  const document = dom.window.document;

  console.log('\n== connectors: pure helpers ==');
  {
    const list = C.normalizeConnectors(items());
    check('normalizeConnectors: the limit and every item; an odd answer is empty', list.limit === 10 && list.items.length === 5 && eq(C.normalizeConnectors(null), { limit: 10, items: [] }));
    check('normalizeItem: the account only while connected', list.items[1].account === 'alice@example.test' && list.items[4].account === null);
    check('statusText: connected names the account; expired and shared say so',
      C.statusText(list.items[1]).text === 'Connected as alice@example.test' && C.statusText(list.items[4]).text === 'Sign-in expired'
      && C.statusText(list.items[2]).text === 'Shared access, not your own account' && C.statusText(list.items[3]).text === 'Not enabled');
    check('needsSignIn / signInLabel: first time "Sign in", after "Sign in again"; a shared connector none',
      C.needsSignIn(list.items[0]) && C.signInLabel(list.items[0]) === 'Sign in' && C.signInLabel(list.items[4]) === 'Sign in again'
      && !C.needsSignIn(list.items[2]) && !C.needsSignIn(list.items[3]));
    check('canDisconnect: a personal connector with a token only', C.canDisconnect(list.items[1]) && C.canDisconnect(list.items[4]) && !C.canDisconnect(list.items[0]) && !C.canDisconnect(list.items[2]));
    check('showsNotice: the first sign-in of a mail or calendar connector only',
      C.showsNotice(list.items[0]) && !C.showsNotice(list.items[4]) && !C.showsNotice({ ...list.items[0], type: 'mcp' }));
    check('the notice is the fixed text of the plan', C.TEXTS.notice === 'What you connect is read by the AI model: its content (mail, calendar entries, messages, files) can appear in answers and in this conversation\u2019s history. Nothing is sent, posted or uploaded until you confirm it on a card.');
    check('sharedNames / sharesText: the other connectors of one sign-in', eq(C.sharedNames(list.items[0], list.items), ['Calendar']) && C.sharesText(['Calendar']) === 'Same sign-in as Calendar' && C.sharesText([]) === '');
    const una = C.normalizeItem({ id: 'u1', name: 'Gone', kind: 'personal', enabled: true, status: 'unavailable', account: 'x', shares_sign_in: ['k1'] });
    check('unavailable: kept as a status, no account, no sign-in, no disconnect, still counted as enabled',
      una.status === 'unavailable' && una.account === null && C.statusText(una).text === C.TEXTS.unavailable && !C.needsSignIn(una) && !C.canDisconnect(una)
      && C.enabledCount([una]) === 1 && C.isUnavailable(una));
    check('sharedNames: an entry named by slug matches too', eq(C.sharedNames({ ...list.items[0], shares_sign_in: ['calendar'] }, list.items), ['Calendar']));
    const q = C.disconnectText(list.items[1], list.items);
    check('disconnectText: names every connector of the sign-in and how to withdraw the permission', q.text.startsWith('Calendar and Work mail share one sign-in') && q.text.includes(C.TEXTS.revoke_hint) && !q.text.includes(C.TEXTS.mcp_shared_key));
    const four = [{ id: 'a', name: 'Teams chats', shares_sign_in: ['b', 'c', 'd'] }, { id: 'b', name: 'Work files' },
      { id: 'c', name: 'Work mail' }, { id: 'd', name: 'Work Teams' }];
    check('disconnectText: four connectors of one sign-in read as one list', C.disconnectText(four[0], four).text
      .startsWith('Teams chats, Work files, Work mail and Work Teams share one sign-in'));
    check('disconnectText: an mcp connector says admin agents on the same server lose the sign-in too', C.disconnectText({ ...list.items[2], type: 'mcp', shares_sign_in: [] }, []).text.includes(C.TEXTS.mcp_shared_key));
    check('signInPath encodes the id', C.signInPath('a/b') === '/chat/api/my/connectors/a%2Fb/sign-in');
    check('validateAgentConnectors: null (all) or at most 10 distinct ids',
      C.validateAgentConnectors(null) === '' && C.validateAgentConnectors([]) === '' && C.validateAgentConnectors(['a', 'a']) === C.TEXTS.agent_limit
      && C.validateAgentConnectors(Array.from({ length: 11 }, (_, i) => `c${i}`)) === C.TEXTS.agent_limit);
    const card = C.normalizeCard(mailCard());
    check('normalizeCard: a list value is one string; the account and digest kept', card.fields[0].value === 'bob@example.test, carol@example.test' && card.account === 'alice@example.test' && card.digest === 'd1');
    check('normalizeCard: a bad id or no object is null; odd fields read as a dash, never as markup',
      C.normalizeCard({ id: '<script>' }) === null && C.normalizeCard(null) === null
      && eq(C.normalizeCard({ id: 'abc', fields: [{ label: 3, value: { x: 1 } }], status: 'weird' }).fields, [{ label: '\u2014', value: '\u2014' }])
      && C.normalizeCard({ id: 'abc', status: 'weird' }).status === 'pending');
    check('cardOfPart: a stored part is the Card (its keys, or under card)', C.cardOfPart({ type: 'confirm', ...mailCard() }).title === 'Send mail' && C.cardOfPart({ type: 'confirm', id: CARD_ID, card: mailCard() }).id === CARD_ID);
    check('cardOfPart: {type, id, card: null} (the request is gone) and a bare {type, id} are no card, never an empty pending one',
      C.cardOfPart({ type: 'confirm', id: CARD_ID, card: null }) === null && C.cardOfPart({ type: 'confirm', id: CARD_ID }) === null);
    const typed = C.normalizeCard(mailCard({ fields: [{ label: 'Online meeting', value: true }, { label: 'Room', value: null }, { label: 'Count', value: 3 }, { label: 'Ids', value: ['a', 7] }] }));
    check('normalizeCard: field values of every type the server sends (bool, null, number, list)', eq(typed.fields.map((f) => f.value), ['yes', '\u2014', '3', 'a, 7']));
    const btn = (action, title = '') => C.cardButtons({ action, title });
    check('cardButtons: keyed on the closed list of actions, never on the title',
      eq(btn('mail_send'), { confirm: 'Send', decline: 'Don\u2019t send' }) && btn('mail_send_reply').confirm === 'Send' && btn('mail_send_draft').confirm === 'Send'
      && btn('calendar_create_event').confirm === 'Create meeting' && btn('calendar_update_event').confirm === 'Change meeting' && btn('calendar_cancel_event').confirm === 'Cancel meeting'
      && eq(btn('run_tool', 'Run create_ticket'), { confirm: 'Run', decline: 'Don\u2019t run' }));
    check('cardButtons: "unknown", or an action outside the list, has no confirm button (a title is no hint)',
      btn('unknown').confirm === null && btn('unknown').decline === 'Don\u2019t send' && btn('post_message', 'Send mail').confirm === null && btn('', 'Run x').confirm === null);
    check('cardButtons: the decline button follows the action (mail and unknown "Don\u2019t send")',
      btn('mail_send').decline === 'Don\u2019t send' && btn('mail_send_reply').decline === 'Don\u2019t send' && btn('mail_send_draft').decline === 'Don\u2019t send'
      && btn('calendar_create_event').decline === 'Don\u2019t create' && btn('calendar_update_event').decline === 'Don\u2019t change'
      && btn('calendar_cancel_event').decline === 'Keep the meeting' && btn('run_tool').decline === 'Don\u2019t run'
      && btn('unknown').decline === 'Don\u2019t send' && btn('post_message').decline === 'Don\u2019t send');
    const declined = (action, message = '') => C.cardStatusText({ action, status: 'declined', outcome: message ? { code: 'declined', message } : null }).text;
    check('cardStatusText: a declined card without the server\u2019s text is worded for its action',
      declined('mail_send') === 'Not sent: you chose not to send it.' && declined('unknown') === 'Not sent: you chose not to send it.'
      && declined('calendar_create_event') === 'Not created: you chose not to create the meeting.'
      && declined('calendar_update_event') === 'Not changed: you chose not to change the meeting.'
      && declined('calendar_cancel_event') === 'Not cancelled: you kept the meeting.'
      && declined('run_tool') === 'Not run: you chose not to run it.');
    check('cardStatusText: a declined card shows the server\u2019s text when it sends one',
      declined('calendar_cancel_event', 'Kept: the meeting was not cancelled.') === 'Kept: the meeting was not cancelled.');
    check('normalizeCard: connector_type is read, from the card or else its connector',
      C.normalizeCard(mailCard({ connector_type: 'gmail' })).connector_type === 'gmail' && C.normalizeCard(mailCard()).connector_type === 'outlook_mail');
    check('cardStatusText: tool_error is worded like the server (the tool ran), never "Not sent"',
      C.cardStatusText({ status: 'failed', outcome: { code: 'tool_error', message: '' } }).text === 'The tool ran and reported an error.'
      && C.cardStatusText({ status: 'failed', outcome: { code: 'tool_error', message: 'The tool ran and reported an error.' } }).text === 'The tool ran and reported an error.');
    check('cardStatusText: the outcome message is the server\u2019s; a code without one falls back to ours',
      C.cardStatusText({ status: 'done', outcome: { code: 'sent', message: 'Sent to 2 recipients.' } }).text === 'Sent to 2 recipients.'
      && C.cardStatusText({ status: 'failed', outcome: { code: 'draft_changed', message: '' } }).text === 'Not sent: the draft changed since this card was made.'
      && C.cardStatusText({ status: 'unknown', outcome: null }).text === C.TEXTS.card_unknown);
    check('isPastExpiry: a pending card past expires_at shows as expired', C.shownStatus({ status: 'pending', expires_at: '2000-01-01T00:00:00Z' }) === 'expired' && C.shownStatus({ status: 'pending', expires_at: '2099-01-01T00:00:00Z' }) === 'pending');
    check('bodyLabel counts code points, as the server does', C.bodyLabel('\u{1F600}\u{1F600}') === 'Message (2 characters)' && C.charCount('\u{1F600}') === 1);
    check('visibleValue: a bidi override or zero width in a field is made visible', C.visibleValue('bob@example.test\u202Etxt.exe') === 'bob@example.test[U+202E]txt.exe' && C.visibleValue('plain') === 'plain');
    check('connectorPart: only a sign-in status; the name is text', eq(C.connectorPart({ connector_id: 7, name: 'Work mail', status: 'needs_sign_in' }), { type: 'connector', connector_id: '7', name: 'Work mail', status: 'needs_sign_in' })
      && C.connectorPart({ connector_id: 7, status: 'connected' }) === null);
    check('isConnectorsHash', C.isConnectorsHash('#/connectors') && !C.isConnectorsHash('#/connectorsx') && !C.isConnectorsHash('#/memory'));
  }

  console.log('\n== connectors: api and parts ==');
  {
    const api = await import('../static/chat/api.js');
    const calls = [];
    globalThis.fetch = fakeFetch({}, calls, null);
    await api.listConnectors();
    await api.setConnectorEnabled('k/1', 'yes');
    await api.disconnectConnector('k1');
    await api.getConfirmation('c 1', CARD_ID);
    await api.decideConfirmation('c1', CARD_ID, 'confirm', 'd1');
    await api.decideConfirmation('c1', CARD_ID, 'anything', null);
    check('api: the routes and bodies of the contract', eq(calls.map((c) => `${c.method} ${c.path}`), [
      'GET /my/connectors', 'PUT /my/connectors/k%2F1', 'DELETE /my/connectors/k1/sign-in', `GET /conversations/c%201/confirmations/${CARD_ID}`,
      `POST /conversations/c1/confirmations/${CARD_ID}`, `POST /conversations/c1/confirmations/${CARD_ID}`,
    ]) && eq(calls[1].body, { enabled: false }) && eq(calls[4].body, { decision: 'confirm', digest: 'd1' }) && eq(calls[5].body, { decision: 'decline', digest: '' }));

    const { applyEvent, newAssistantMessage, contextViewModel } = await import('../static/chat/state.js');
    let a = newAssistantMessage();
    a = applyEvent(a, { type: 'connector', data: { connector_id: 'k1', name: 'Work mail', status: 'needs_sign_in' } });
    a = applyEvent(a, { type: 'connector', data: { connector_id: 'k1', name: 'Work mail', status: 'sign_in_expired' } });
    a = applyEvent(a, { type: 'confirm', data: mailCard() });
    a = applyEvent(a, { type: 'confirm', data: mailCard({ status: 'done' }) });
    a = applyEvent(a, { type: 'confirm', data: { id: 'not an id' } });
    check('reducer: one connector part per connector, one confirm part per card, the latest wins; a bad card is dropped',
      a.parts.length === 2 && a.parts[0].status === 'sign_in_expired' && a.parts[1].type === 'confirm' && a.parts[1].card.status === 'done');
    const vm = contextViewModel({ tools: [{ kind: 'connector', name: 'work_mail', connector: 'Work mail', status: 'connected' }, { kind: 'connector', name: 'srv', agent: 'btp-admin' }] });
    check('context view: a catalogue connector shows its name and status; an agent\u2019s keeps "from"',
      vm.tools[0].label === 'Connectors' && vm.tools[0].items[0].connector === 'Work mail' && vm.tools[0].items[0].status === 'Connected' && vm.tools[0].items[1].agent === 'btp-admin');
  }

  console.log('\n== connectors: the sign-in window ==');
  {
    const S = await import('../static/chat/connectorSignin.js');
    const timers = [];
    const setTimer = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
    const run = async () => { const t = timers.shift(); await t.fn(); await tick(1); };
    let opened = null;
    const blocked = S.startSignIn('k1', { open: (u) => { opened = u; return null; }, setTimer, clearTimer: () => {} });
    check('blocked window: null, nothing polled', blocked === null && opened === '/chat/api/my/connectors/k1/sign-in' && timers.length === 0);
    const win = { closed: false };
    let status = 'needs_sign_in';
    let reads = 0;
    const ends = [];
    let clock = 0;
    const h = S.startSignIn('k1', {
      open: () => win, setTimer, clearTimer: () => {}, now: () => clock,
      list: async () => { reads++; return { connectors: [{ id: 'k1', kind: 'personal', enabled: true, status }] }; },
      onEnd: (r, item) => ends.push([r, item?.status]),
    });
    check('a sign-in polls every 2 s', h && timers[0].ms === 2000 && S.signingIn('k1'));
    await run();
    check('still waiting: polled again', reads === 1 && timers.length === 1 && !ends.length);
    status = 'connected';
    await run();
    check('connected: ends, no further poll', eq(ends, [['connected', 'connected']]) && timers.length === 0 && !S.signingIn('k1'));
    ends.length = 0; status = 'needs_sign_in';
    S.startSignIn('k1', { open: () => ({ closed: true }), setTimer, clearTimer: () => {}, now: () => clock, list: async () => ({ connectors: [{ id: 'k1', kind: 'personal', enabled: true, status }] }), onEnd: (r) => ends.push(r) });
    await run();
    check('window closed: one last read, then it ends', eq(ends, ['closed']) && timers.length === 0);
    ends.length = 0; clock = 0;
    S.startSignIn('k1', { open: () => ({ closed: false }), setTimer, clearTimer: () => {}, now: () => clock, list: async () => ({ connectors: [] }), onEnd: (r) => ends.push(r) });
    clock = 5 * 60 * 1000;
    await run();
    check('after 5 minutes it stops', eq(ends, ['timeout']));
  }

  console.log('\n== connectors: the confirmation card ==');
  {
    const { createConfirmCard, createConnectorPart } = await import('../static/chat/render/confirmCard.js');
    const decided = [];
    let answer = () => mailCard({ status: 'done', outcome: { code: 'sent', message: 'Sent.' }, decided_at: '2026-12-24T09:01:00Z' });
    let release;
    const gate = () => new Promise((r) => { release = r; });
    const card = createConfirmCard(C.normalizeCard(mailCard()), {
      conversationId: CID,
      decide: async (cid, id, decision, digest) => { decided.push([cid, id, decision, digest]); await gate(); return answer(); },
      reread: async () => mailCard({ digest: 'd2', fields: [{ label: 'To', value: 'bob@example.test' }] }),
    });
    document.body.appendChild(card.el);
    const q = (s) => card.el.querySelector(s);
    const all = (s) => [...card.el.querySelectorAll(s)];
    check('card: title, connector, account and every field as text', q('.cc-title').textContent === 'Send mail' && q('.cc-source').textContent === 'Work mail \u00b7 Outlook mail'
      && eq(all('.cc-field dt').map((n) => n.textContent), ['From account', 'To', 'Subject']) && all('.cc-field dd')[1].textContent === 'bob@example.test, carol@example.test');
    check('card: the whole body, as text (no element inside), scrollable by keyboard', q('.cc-body').textContent === mailCard().body && q('.cc-body').children.length === 0
      && q('.cc-body').tabIndex === 0 && q('.cc-body').getAttribute('role') === 'region' && q('.cc-body-label').textContent.startsWith('Message ('));
    check('card: no HTML anywhere (no markup from the body or fields)', !card.el.querySelector('b, strong, a, script, img'));
    const [decline, go] = all('.cc-actions button');
    check('card: "Don\u2019t send" and "Send", plain buttons, neither focused nor a default action',
      decline.textContent === 'Don\u2019t send' && go.textContent === 'Send' && go.type === 'button' && decline.type === 'button'
      && !card.el.closest('form') && document.activeElement !== go && !go.hasAttribute('autofocus'));
    go.click();
    await tick(1);
    check('card: both buttons disabled while deciding; the decision names conversation, card, digest', go.disabled && decline.disabled
      && eq(decided[0], [CID, CARD_ID, 'confirm', 'd1']) && q('.cc-status').textContent === C.TEXTS.card_sending);
    go.click();
    check('card: a second click while deciding sends nothing', decided.length === 1);
    release();
    await tick();
    check('card: updates from the answer: done, no buttons, the outcome text', card.el.classList.contains('status-done') && q('.cc-actions').hidden && q('.cc-status').textContent === 'Sent.');

    // 409: the server's fixed text, then the card is read again
    const c2 = createConfirmCard(C.normalizeCard(mailCard()), {
      conversationId: CID,
      decide: async () => { const e = new Error('x'); e.status = 409; e.detail = 'This request changed: reload it.'; throw e; },
      reread: async () => mailCard({ digest: 'd2', fields: [{ label: 'To', value: 'bob@example.test' }] }),
    });
    c2.el.querySelector('.cc-confirm').click();
    await tick();
    check('card: a 409 shows the server\u2019s text and the card read again (new digest, buttons back)',
      c2.el.querySelector('.cc-error').textContent === 'This request changed: reload it.' && !c2.el.querySelector('.cc-error').hidden
      && c2.card().digest === 'd2' && c2.el.querySelectorAll('.cc-field').length === 2 && !c2.el.querySelector('.cc-confirm').disabled);
    // 409 "can no longer be sent": the re-read card is failed, its buttons gone, its outcome the server's text
    const gone = createConfirmCard(C.normalizeCard(mailCard()), {
      conversationId: CID,
      decide: async () => { const e = new Error('x'); e.status = 409; e.detail = 'This request can no longer be sent.'; throw e; },
      reread: async () => mailCard({ status: 'failed', outcome: { code: 'connector_unavailable', message: 'Not sent: the connector is no longer available.' } }),
    });
    gone.el.querySelector('.cc-confirm').click();
    await tick();
    check('card: 409 "can no longer be sent" shows the text, then the failed card without buttons',
      gone.el.querySelector('.cc-error').textContent === 'This request can no longer be sent.' && gone.el.querySelector('.cc-actions').hidden
      && gone.el.querySelector('.cc-status').textContent === 'Not sent: the connector is no longer available.');
    const texts = [];
    for (const [status, detail] of [[403, 'A signed-in user is required'], [413, 'The request body is larger than 4 KB'], [422, 'decision must be confirm or decline'], [500, 'Internal']]) {
      const c = createConfirmCard(C.normalizeCard(mailCard()), { conversationId: CID, decide: async () => { const e = new Error('x'); e.status = status; e.detail = detail; throw e; } });
      c.el.querySelector('.cc-confirm').click();
      await tick();
      texts.push(c.el.querySelector('.cc-error').textContent);
    }
    check('card: 403 / 413 / 422 show the server\u2019s fixed text, a 500 the local one',
      eq(texts, ['A signed-in user is required', 'The request body is larger than 4 KB', 'decision must be confirm or decline', C.TEXTS.card_decide_failed]));
    const declines = [];
    const c3 = createConfirmCard(C.normalizeCard(mailCard()), { conversationId: CID, decide: async (cid, id, d) => { declines.push(d); return mailCard({ status: 'declined' }); } });
    document.body.append(c3.el);
    c3.el.querySelector('.cc-decline').focus();
    c3.el.querySelector('.cc-decline').click();
    await tick();
    check('card: Don\u2019t send declines; the card says nothing was sent', eq(declines, ['decline']) && c3.el.querySelector('.cc-status').textContent === C.TEXTS.card_declined && c3.el.querySelector('.cc-actions').hidden);
    check('card: once decided the focus moves to the card\u2019s status, not to the page', document.activeElement === c3.el.querySelector('.cc-status'));
    c3.el.remove();
    const c4 = createConfirmCard(C.normalizeCard(mailCard({ expires_at: '2000-01-01T00:00:00Z' })), { conversationId: CID, decide: async () => { throw new Error('never'); } });
    check('card: past its expiry it reads expired, without buttons', c4.el.classList.contains('status-expired') && c4.el.querySelector('.cc-actions').hidden && c4.el.querySelector('.cc-status').textContent === C.TEXTS.card_expired);
    const c6 = createConfirmCard(C.normalizeCard({ ...mailCard(), action: 'unknown' }), { conversationId: CID });
    check('card: an unknown action shows only "Don\u2019t send", no confirm button',
      c6.el.querySelectorAll('.cc-actions button:not([hidden])').length === 1 && c6.el.querySelector('.cc-actions button:not([hidden])').textContent === 'Don\u2019t send');
    const acct = (c) => {
      const dt = [...c.el.querySelectorAll('.cc-field dt')].find((n) => n.textContent === C.TEXTS.card_account);
      return dt ? dt.nextElementSibling.textContent : null;
    };
    const shared = (kind, over = {}) => createConfirmCard(C.normalizeCard({ ...mailCard(), connector: { id: 'k3', name: 'Tickets', type: 'mcp', kind }, connector_type: 'mcp', action: 'run_tool', title: 'Run create_ticket', account: null, ...over }), { conversationId: CID });
    const c7 = shared('shared');
    check('card: a shared connector\u2019s null account reads "Shared access (not your account)", never the user\u2019s address',
      acct(c7) === C.TEXTS.card_shared_account && C.TEXTS.card_shared_account === 'Shared access (not your account)' && !c7.el.textContent.includes('alice@example.test')
      && c7.el.querySelector('.cc-source').textContent.startsWith('Tickets'));
    check('card: so does an agent_tools connector, also when the account is ""', acct(shared('agent_tools', { account: '' })) === C.TEXTS.card_shared_account);
    check('card: a null account on a personal or single-sign-on connector keeps the dash',
      acct(shared('personal')) === '\u2014' && acct(shared('single_sign_on')) === '\u2014');
    const removed = createConfirmCard(C.normalizeCard({ ...mailCard(), connector: { id: 'k1', name: 'Removed connector', type: 'outlook_mail', kind: null }, account: null }), { conversationId: CID });
    check('card: kind null (a removed entry): no account line at all, neither a dash nor "Shared access"',
      acct(removed) === null && acct(shared(undefined)) === null && removed.el.querySelector('.cc-source').textContent.startsWith('Removed connector'));
    check('card: an account the server sends is shown as sent', acct(shared('personal', { account: 'alice@example.test' })) === 'alice@example.test');
    check('normalizeCard: connector.kind from the closed list, anything else empty',
      C.normalizeCard({ ...mailCard(), connector: { id: 'x', name: 'X', type: 'mcp', kind: 'shared' } }).connector.kind === 'shared'
      && C.normalizeCard({ ...mailCard(), connector: { id: 'x', name: 'X', type: 'mcp', kind: '<b>' } }).connector.kind === '');
    const c5 = createConfirmCard(C.normalizeCard({ ...mailCard(), title: 'Cancel meeting', action: 'calendar_cancel_event', body: '', fields: [{ label: 'Meeting', value: 'Review \u202Egnp.exe' }] }), { conversationId: CID });
    check('card: a meeting card names its button; no body block; a bidi override is shown', c5.el.querySelector('.cc-confirm').textContent === 'Cancel meeting'
      && c5.el.querySelector('.cc-body-wrap').hidden && c5.el.querySelectorAll('.cc-field dd')[1].textContent === 'Review [U+202E]gnp.exe');

    // the connector part
    const begun = [];
    let endFn = null;
    const part = createConnectorPart({ type: 'connector', connector_id: 'k1', name: 'Work mail', status: 'needs_sign_in' }, { begin: (id, o) => { begun.push(id); endFn = o.onEnd; return {}; } });
    check('connector part: the name, the notice of a first sign-in and a Sign in button', part.el.querySelector('.cp-text').textContent === 'Work mail needs a sign-in before the agents can use it.'
      && !part.el.querySelector('.cp-notice').hidden && part.el.querySelector('.cp-signin').textContent === 'Sign in');
    part.el.querySelector('.cp-signin').click();
    check('connector part: the click starts the sign-in at once and waits', eq(begun, ['k1']) && part.el.querySelector('.cp-signin').disabled && part.el.querySelector('.cp-status').textContent === C.TEXTS.waiting);
    endFn('connected');
    check('connector part: connected says to send again; the button goes', part.el.querySelector('.cp-status').textContent === C.TEXTS.part_connected && part.el.querySelector('.cp-signin').hidden);
    const blockedPart = createConnectorPart({ type: 'connector', connector_id: 'k5', name: 'Old mail', status: 'sign_in_expired' }, { begin: () => null });
    blockedPart.el.querySelector('.cp-signin').click();
    check('connector part: expired says so, "Sign in again", no notice; a blocked window is said', blockedPart.el.querySelector('.cp-signin').textContent === 'Sign in again'
      && blockedPart.el.querySelector('.cp-notice').hidden && blockedPart.el.querySelector('.cp-status').textContent === C.TEXTS.popup_blocked);
    card.el.remove();

    // inside an answer: the slot keeps the card across re-renders
    const { createMessageList } = await import('../static/chat/render/messages.js');
    const log = document.createElement('section');
    log.className = 'log';
    const col = document.createElement('div');
    log.appendChild(col);
    document.body.appendChild(log);
    const list = createMessageList(col, {});
    const msg = { id: 'm1', role: 'assistant', content: 'I prepared the mail.', status: 'done', files: [],
      parts: [{ type: 'text', text: 'I prepared the mail.' }, { type: 'connector', connector_id: 'k2', name: 'Calendar', status: 'needs_sign_in' }, { type: 'confirm', ...mailCard() }] };
    list.render({ id: CID, messages: [msg] });
    const slot = col.querySelector('.connect-slot');
    const first = slot.querySelector('.confirm-card');
    list.render({ id: CID, messages: [{ ...msg }] });
    check('answer: a sign-in notice and the card below the text; the card element survives a re-render',
      !slot.hidden && slot.querySelector('.connector-part') && first && slot.querySelector('.confirm-card') === first && slot.previousElementSibling.classList.contains('body'));
    const calls = [];
    globalThis.fetch = fakeFetch({ [`POST /conversations/${CID}/confirmations/${CARD_ID}`]: { status: 200, body: mailCard({ status: 'declined' }) } }, calls, null);
    first.querySelector('.cc-decline').click();
    await tick();
    check('answer: the card decides through the conversation\u2019s route', calls.at(-1).path === `/conversations/${CID}/confirmations/${CARD_ID}` && eq(calls.at(-1).body, { decision: 'decline', digest: 'd1' })
      && first.classList.contains('status-declined'));
    log.remove();
  }

  console.log('\n== connectors: the page ==');
  {
    const { createConnectorsPage } = await import('../static/chat/render/connectors.js');
    const D = dom.window.HTMLDialogElement.prototype;
    if (!D.showModal) { D.showModal = function () { this.open = true; }; D.close = function () { this.open = false; this.dispatchEvent(new dom.window.Event('close')); }; }
    let state = items();
    const calls = [];
    const routes = {
      'GET /my/connectors': () => ({ body: state }),
      'PUT /my/connectors/k4': ({ body }) => ({ body: { ...state.connectors[3], enabled: body.enabled, status: 'needs_sign_in' } }),
      'PUT /my/connectors/k3': { status: 409, body: { detail: 'You can enable at most 10 connectors' } },
      'DELETE /my/connectors/k2/sign-in': () => { state = { ...state, connectors: state.connectors.map((c) => (c.id === 'k1' || c.id === 'k2' ? { ...c, status: 'needs_sign_in', account: null } : c)) }; return { body: { disconnected: ['k1', 'k2'] } }; },
    };
    globalThis.fetch = fakeFetch(routes, calls, null);
    const notes = [];
    const begun = [];
    const host = document.createElement('div');
    document.body.appendChild(host);
    const page = createConnectorsPage(host, { notify: (t, k) => notes.push([t, k || 'info']), begin: (id, o) => { begun.push(id); page.__end = o.onEnd; return {}; } });
    await page.show();
    const rows = () => [...host.querySelectorAll('.connector-row')];
    const row = (id) => host.querySelector(`.connector-row[data-id="${id}"]`);
    check('page: one row per connector with its type, the count of enabled', rows().length === 5 && row('k1').querySelector('.connector-type').textContent === 'Outlook mail'
      && host.querySelector('.connectors-count').textContent === '4 of 10 enabled');
    check('page: statuses as text: connected as, shared access, expired', row('k2').querySelector('.connector-status').textContent === 'Connected as alice@example.test'
      && row('k3').querySelector('.connector-status').textContent === 'Shared access, not your own account' && row('k5').querySelector('.connector-status').textContent === 'Sign-in expired');
    check('page: the notice before the first sign-in of mail; the Sign in button points at it', row('k1').querySelector('.connector-notice').textContent === C.TEXTS.notice
      && row('k1').querySelector('.connector-signin').getAttribute('aria-describedby') === row('k1').querySelector('.connector-notice').id && !row('k5').querySelector('.connector-notice'));
    check('page: Sign in / Sign in again / Disconnect where they apply; switches labelled by name',
      row('k1').querySelector('.connector-signin').textContent === 'Sign in' && row('k5').querySelector('.connector-signin').textContent === 'Sign in again'
      && !row('k3').querySelector('.connector-signin') && row('k2').querySelector('.connector-disconnect') && !row('k1').querySelector('.connector-disconnect')
      && row('k1').querySelector('.connector-toggle').getAttribute('aria-label') === 'Use in my conversations: Work mail');
    check('page: an advanced connector carries the tag; one sign-in shared is said', row('k4').querySelector('.badge.dev').textContent === 'Advanced' && row('k2').querySelector('.connector-shares').textContent === 'Same sign-in as Work mail');
    row('k1').querySelector('.connector-signin').click();
    check('page: Sign in starts the window inside the click and the row waits', eq(begun, ['k1']) && row('k1').querySelector('.connector-message').textContent === C.TEXTS.waiting);
    page.__end('connected', { ...items().connectors[0], status: 'connected', account: 'alice@example.test' });
    check('page: a finished sign-in updates the row and says so', row('k1').querySelector('.connector-status').textContent === 'Connected as alice@example.test' && notes.at(-1)[0] === C.TEXTS.signed_in && !row('k1').querySelector('.connector-message'));
    const box4 = row('k4').querySelector('.connector-toggle');
    box4.checked = true;
    box4.dispatchEvent(new dom.window.Event('change'));
    await tick();
    check('page: switching on PUTs {enabled: true} and shows the answer', eq(calls.find((c) => c.method === 'PUT').body, { enabled: true }) && row('k4').querySelector('.connector-toggle').checked
      && row('k4').querySelector('.connector-status').textContent === 'Sign-in needed');
    const box3 = row('k3').querySelector('.connector-toggle');
    box3.checked = false;
    box3.dispatchEvent(new dom.window.Event('change'));
    await tick();
    check('page: a 409 shows the server\u2019s text; the switch shows the stored state again', notes.at(-1)[0] === 'You can enable at most 10 connectors' && notes.at(-1)[1] === 'error' && row('k3').querySelector('.connector-toggle').checked);
    row('k2').querySelector('.connector-disconnect').click();
    const dlg = document.querySelector('dialog.connectors-confirm');
    check('page: Disconnect asks first, Cancel has the focus, the question names both connectors', dlg.open && document.activeElement?.textContent === 'Cancel'
      && dlg.querySelector('p').textContent.startsWith('Calendar and Work mail share one sign-in'));
    dlg.querySelector('.btn.danger').click();
    await tick();
    check('page: the DELETE goes, the list is read again', calls.some((c) => c.method === 'DELETE' && c.path === '/my/connectors/k2/sign-in') && row('k2').querySelector('.connector-status').textContent === 'Sign-in needed' && notes.at(-1)[0] === C.TEXTS.disconnected);
    // the limit: a full list disables the switches of connectors that are off
    state = { limits: { enabled: 1 }, connectors: [items().connectors[1], { ...items().connectors[3], audience: 'everyone' }] };
    await page.load();
    check('page: at the limit a connector that is off cannot be switched on, and says why', row('k4').querySelector('.connector-toggle').disabled && row('k4').querySelector('.connector-limit').textContent === C.TEXTS.limit_hint
      && row('k4').querySelector('.connector-toggle').getAttribute('aria-describedby') === row('k4').querySelector('.connector-limit').id);
    // an entry the user enabled that is no longer offered: listed, counted, removable, never signed in
    const gone = { id: 'k9', slug: 'old_tools', type: 'mcp', name: 'Old tools', description: '', audience: 'everyone', kind: 'personal', enabled: true, status: 'unavailable', account: null, shares_sign_in: [] };
    state = { limits: { enabled: 2 }, connectors: [items().connectors[1], { ...items().connectors[3], audience: 'everyone' }, gone] };
    routes['PUT /my/connectors/k9'] = ({ body }) => ({ body: { ...gone, enabled: body.enabled } });
    await page.load();
    check('page: an unavailable connector says so, has Remove and no switch, sign-in or disconnect',
      row('k9').querySelector('.connector-status').textContent === C.TEXTS.unavailable && row('k9').querySelector('.connector-unavailable').textContent === C.TEXTS.unavailable_hint
      && row('k9').querySelector('.connector-remove').textContent === C.TEXTS.remove && row('k9').querySelector('.connector-remove').getAttribute('aria-label') === 'Remove: Old tools'
      && !row('k9').querySelector('.connector-toggle') && !row('k9').querySelector('.connector-signin') && !row('k9').querySelector('.connector-disconnect'));
    check('page: an unavailable connector counts against the limit', host.querySelector('.connectors-count').textContent === '2 of 2 enabled' && row('k4').querySelector('.connector-toggle').disabled);
    row('k9').querySelector('.connector-remove').click();
    await tick();
    check('page: Remove PUTs {enabled: false}, the row goes and frees the place', eq(calls.filter((c) => c.path === '/my/connectors/k9').at(-1)?.body, { enabled: false })
      && !row('k9') && notes.at(-1)[0] === C.TEXTS.removed && !row('k4').querySelector('.connector-toggle').disabled && host.querySelector('.connectors-count').textContent === '1 of 2 enabled');
    state = { limits: { enabled: 10 }, connectors: [] };
    await page.load();
    check('page: none offered says so', host.querySelector('.connectors-empty').textContent === C.TEXTS.empty);
    // a sign-in that timed out here but finished in another tab: the page re-reads on focus and drops the stale message
    const stale = items().connectors;
    state = { limits: { enabled: 10 }, connectors: [stale[0], stale[4]] };
    await page.load();
    page.__end = null;
    row('k1').querySelector('.connector-signin').click();
    page.__end('timeout', null);
    check('refocus: the timeout message is shown', row('k1').querySelector('.connector-message')?.textContent === C.TEXTS.signin_timeout);
    state = { limits: { enabled: 10 }, connectors: [{ ...stale[0], status: 'connected', account: 'alice@example.test' }, stale[4]] };
    const nGets = () => calls.filter((c) => c.method === 'GET' && c.path === '/my/connectors').length;
    const before = nGets();
    window.dispatchEvent(new dom.window.Event('focus'));
    await tick();
    check('refocus: focus re-reads; connected shows and the message is gone', nGets() === before + 1 && row('k1').querySelector('.connector-status').textContent === 'Connected as alice@example.test' && !row('k1').querySelector('.connector-message'));
    row('k5').querySelector('.connector-signin').click();
    page.__end('timeout', null);
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    await tick();
    check('refocus: visibilitychange re-reads; a still-unsigned item keeps its message', nGets() === before + 2 && row('k5').querySelector('.connector-message')?.textContent === C.TEXTS.signin_timeout);
    page.hide();
    window.dispatchEvent(new dom.window.Event('focus'));
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    await tick();
    check('refocus: a hidden page does not re-read', nGets() === before + 2);
    host.remove();
  }

  console.log('\n== connectors: the agent editor and the lists ==');
  {
    const { createAgentEditor } = await import('../static/chat/render/agentEditor.js');
    const my = await import('../static/chat/myagents.js');
    const editor = createAgentEditor({ notify: () => {}, onSaved: () => {} });
    const dlg = () => [...document.querySelectorAll('dialog.panel')].at(-1);
    const catalog = { agents: [], skills: [] };
    const mine = { agents: [], skills: [] };
    const conns = C.normalizeConnectors(items()).items;
    editor.openAgent({ agent: null, catalog, mine, models: [], developer: false });
    check('editor: no Connectors field when the page offers none', !dlg().querySelector('.connectors-group'));
    editor.close();
    editor.openAgent({ agent: null, catalog, mine, models: [], developer: false, connectors: conns });
    const g = () => dlg().querySelector('.connectors-group');
    const radios = () => [...g().querySelectorAll('input[type=radio]')];
    const boxes = () => [...g().querySelectorAll('input[type=checkbox]')];
    check('editor: "All my connectors" by default, the picks disabled; one row per connector, not enabled ones marked',
      radios()[0].checked && radios()[0].nextElementSibling.textContent === 'All my connectors' && boxes().length === 5 && boxes().every((b) => b.disabled)
      && boxes()[3].closest('label').querySelector('.check-hint').textContent === C.TEXTS.agent_not_enabled
      && boxes()[0].closest('label').querySelector('.check-name').textContent === 'Work mail \u00b7 Outlook mail');
    let sent = null;
    let answer = { status: 201, body: { id: 'n1', name: 'Mail helper' } };
    globalThis.fetch = async (url, init) => { sent = { url, init }; return { ok: answer.status < 300, status: answer.status, headers: { get: () => 'application/json' }, json: async () => answer.body, text: async () => JSON.stringify(answer.body) }; };
    dlg().querySelector('input[type=text]').value = 'Mail helper';
    dlg().querySelector('textarea.instructions').value = 'Answer my mail.';
    dlg().querySelector('form').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
    await tick();
    const body = JSON.parse(sent.init.body);
    check('editor: "All" sends connectors: null and no tools key', body.connectors === null && !('tools' in body));
    // the old key loads; "Only these" with a pick
    editor.openAgent({ agent: { id: 'a1', name: 'Mail helper', description: '', instructions: 'Do', skills: [], consults: [], tools: ['btp-admin'], connectors: ['k2', 'gone-id'], model: null }, catalog, mine, models: [], developer: false, connectors: conns });
    check('editor: a stored pick opens "Only these" with its boxes ticked; a gone id is said', radios()[1].checked && boxes()[1].checked && !boxes()[0].checked && !boxes()[0].disabled
      && g().querySelector('.check-note').textContent === '1 connector is no longer offered and will be removed when you save.');
    boxes()[0].checked = true;
    boxes()[0].dispatchEvent(new dom.window.Event('change'));
    answer = { status: 200, body: { id: 'a1', name: 'Mail helper' } };
    dlg().querySelector('form').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
    await tick();
    check('editor: "Only these" sends the ticked ids (the gone one dropped), with PUT', sent.init.method === 'PUT' && eq(JSON.parse(sent.init.body).connectors, ['k1', 'k2']));
    // the 11th pick is refused
    const many = Array.from({ length: 11 }, (_, i) => ({ ...conns[0], id: `c${i}`, name: `C${i}` }));
    editor.openAgent({ agent: null, catalog, mine, models: [], developer: false, connectors: many });
    radios()[1].checked = true;
    radios()[1].dispatchEvent(new dom.window.Event('change'));
    for (const b of boxes()) { b.checked = true; b.dispatchEvent(new dom.window.Event('change')); }
    check('editor: an 11th connector is refused with the fixed text', boxes().filter((b) => b.checked).length === 10 && g().querySelector('.field-error').textContent === C.TEXTS.agent_limit);
    // a server 422 at connectors is shown at the field
    editor.openAgent({ agent: null, catalog, mine, models: [], developer: false, connectors: conns });
    dlg().querySelector('input[type=text]').value = 'Mail helper 2';
    dlg().querySelector('textarea.instructions').value = 'Do.';
    radios()[1].checked = true;
    radios()[1].dispatchEvent(new dom.window.Event('change'));
    boxes()[2].checked = true;
    answer = { status: 422, body: { detail: [{ loc: ['body', 'connectors', 0], msg: 'connectors[0]: not a connector you can use', type: 'value_error' }] } };
    dlg().querySelector('form').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
    await tick();
    check('editor: a server 422 at connectors is our fixed text at the field', eq(JSON.parse(sent.init.body).connectors, ['k3']) && g().querySelector('.field-error').textContent === my.SERVER_TEXTS.connectors && g().classList.contains('invalid'));
    editor.close();

    // the lists: "n connectors" on Mine; an older agent with only `tools` keeps "n tools"
    const { createAgentsPage } = await import('../static/chat/render/agents.js');
    globalThis.fetch = async (url) => {
      const b = url.includes('/catalog') ? catalog : url.includes('/my/connectors') ? items()
        : url.includes('/my/agents') ? [
          { id: 'a1', name: 'Picked', description: '', instructions: 'Do', skills: [], consults: [], connectors: ['k1', 'k2'], tools: [], model: null, tier: 'basic' },
          { id: 'a2', name: 'All', description: '', instructions: 'Do', skills: [], consults: [], connectors: null, tools: ['x'], model: null, tier: 'basic' },
          { id: 'a3', name: 'Old', description: '', instructions: 'Do', skills: [], consults: [], tools: ['x'], model: null, tier: 'basic' }] : [];
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => b };
    };
    const host = document.createElement('div');
    document.body.appendChild(host);
    let opened = null;
    const fakeEditor = { openAgent: (o) => { opened = o; }, openSkill() {}, close() {}, isOpen: () => false };
    const pageApi = createAgentsPage(host, { editor: fakeEditor, notify: () => {}, onChat: () => {}, onChanged: () => {}, getModels: () => [], isDeveloper: () => false, connectorsOn: () => true });
    await pageApi.load();
    const badge = (n) => host.querySelectorAll('.list-section.mine .row')[n].querySelector('.badge.tools')?.textContent || null;
    check('lists: "2 connectors" for a pick, nothing for all, "1 tool" for an older agent', badge(0) === '2 connectors' && badge(1) === null && badge(2) === '1 tool', JSON.stringify([badge(0), badge(1), badge(2)]));
    host.querySelector('.list-section.mine .row .row-actions .btn.ghost').click();
    check('lists: Edit hands the editor the user\u2019s connectors', Array.isArray(opened?.connectors) && opened.connectors.length === 5);
    host.remove();
  }

  console.log('\n== connectors: the sidebar link ==');
  {
    const { createSidebar } = await import('../static/chat/render/sidebar.js');
    const host = document.createElement('aside');
    document.body.appendChild(host);
    const sb = createSidebar(host, { onNew() {}, onSearch() {}, onSelect() {} });
    const base = { conversations: [], query: '', currentId: null, principal: 'alice@example.test', view: 'chat' };
    sb.render({ ...base, connectors: false });
    const link = host.querySelector('a.sb-connectors');
    check('sidebar: the Connectors link is hidden unless /me says connectors', link.hidden && link.getAttribute('href') === '#/connectors');
    sb.render({ ...base, connectors: true, view: 'connectors' });
    check('sidebar: shown, and marked current on its page', !link.hidden && link.getAttribute('aria-current') === 'page');
    host.remove();
  }
}
