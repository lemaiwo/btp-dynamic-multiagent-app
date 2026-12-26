// The Microsoft Teams and SharePoint connector sections of the web chat suite
// (release 2.67.0): the two type labels, the four new confirmation card
// actions (post in a channel, reply in a channel, send a chat message, upload a
// file), their buttons, decline wording and outcome texts, and the notice
// before the first sign-in. Imported and run by tests/test_webchat_ui.mjs,
// which owns the jsdom window. Demo data only.

import { fakeFetch } from './webchat_channels_ui.mjs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const CID = 'conv-ms';
const IDS = {
  teams_post_message: '1a1a1a1a-0000-4000-8000-000000000001',
  teams_reply_message: '1a1a1a1a-0000-4000-8000-000000000002',
  teams_send_chat_message: '1a1a1a1a-0000-4000-8000-000000000003',
  files_upload: '1a1a1a1a-0000-4000-8000-000000000004',
};
const TEAMS = { id: 'k-teams', name: 'Team chat', type: 'teams', kind: 'personal' };
const FILES = { id: 'k-files', name: 'Team files', type: 'sharepoint', kind: 'personal' };

// the cards as the server builds them (teams_contract.card, files_contract.card)
const SHAPES = {
  teams_post_message: {
    connector: TEAMS, title: 'Post in channel',
    fields: [{ label: 'Team', value: 'Example team' }, { label: 'Channel', value: 'General' }],
    body: 'The numbers are in.\n<b>not bold</b> and **not markdown**.',
  },
  teams_reply_message: {
    connector: TEAMS, title: 'Reply in channel',
    fields: [{ label: 'Team', value: 'Example team' }, { label: 'Channel', value: 'General' },
      { label: 'In reply to', value: 'Bob Example, 2026-12-24 09:00 UTC: Who has the numbers?' }],
    body: 'I do: they are on the team site.',
  },
  teams_send_chat_message: {
    connector: TEAMS, title: 'Send chat message',
    fields: [{ label: 'Chat', value: 'Chat with Bob Example, Carol Example' }, { label: 'Members', value: '3 people: Alice Example, Bob Example, Carol Example' }],
    body: 'See you at nine.',
  },
  files_upload: {
    connector: FILES, title: 'Upload file',
    fields: [{ label: 'Site', value: 'https://contoso.sharepoint.com/sites/example' }, { label: 'Folder', value: 'Shared Documents/Reports' },
      { label: 'File name', value: 'report.xlsx' }, { label: 'Size', value: '1.2 MB' },
      { label: 'Type', value: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }],
    body: '',
  },
};

function card(action, over = {}) {
  const s = SHAPES[action];
  return {
    id: IDS[action], connector: s.connector, connector_type: s.connector.type, action, title: s.title,
    account: 'alice@example.com', fields: s.fields, body: s.body,
    status: 'pending', outcome: null, created_at: '2026-12-24T09:00:00Z', expires_at: '2099-01-01T00:00:00Z', decided_at: '', digest: 'd1',
    ...over,
  };
}

// the table of the contract: action -> [confirm, decline, declined text, success code, success text]
const TABLE = {
  teams_post_message: ['Post', 'Don\u2019t post', 'Not posted: you chose not to post it.', 'posted', 'Posted.'],
  teams_reply_message: ['Post reply', 'Don\u2019t post', 'Not posted: you chose not to post it.', 'posted', 'Posted.'],
  teams_send_chat_message: ['Send', 'Don\u2019t send', 'Not sent: you chose not to send it.', 'sent', 'Sent.'],
  files_upload: ['Upload', 'Don\u2019t upload', 'Not uploaded: you chose not to upload it.', 'uploaded', 'Uploaded.'],
};

const NOTICE = 'What you connect is read by the AI model: its content (mail, calendar entries, messages, files) can appear in answers and in this conversation\u2019s history. Nothing is sent, posted or uploaded until you confirm it on a card.';

export async function runConnectorMsSections({ check, eq, dom }) {
  const C = await import('../static/chat/connectors.js');
  const { createConfirmCard, createConnectorPart } = await import('../static/chat/render/confirmCard.js');
  const document = dom.window.document;

  console.log('\n== connectors (Teams, SharePoint): pure helpers ==');
  {
    check('typeLabel: Microsoft Teams and SharePoint', C.typeLabel('teams') === 'Microsoft Teams' && C.typeLabel('sharepoint') === 'SharePoint');
    check('the notice is the design\u2019s reworded text', C.TEXTS.notice === NOTICE);
    const btn = (action) => C.cardButtons({ action });
    check('cardButtons: the confirm and decline labels of the table',
      Object.entries(TABLE).every(([a, [confirm, decline]]) => eq(btn(a), { confirm, decline })));
    const declined = (action, message = '') => C.cardStatusText({ action, status: 'declined', outcome: message ? { code: 'declined', message } : null }).text;
    check('cardStatusText: a declined card without the server\u2019s text is worded for its action',
      Object.entries(TABLE).every(([a, [, , text]]) => declined(a) === text));
    check('cardStatusText: a declined card shows the server\u2019s text when it sends one',
      declined('files_upload', 'Not uploaded: declined.') === 'Not uploaded: declined.' && declined('teams_post_message', 'Kept back.') === 'Kept back.');
    const done = (action, code, message = '') => C.cardStatusText({ action, status: 'done', outcome: { code, message } });
    check('cardStatusText: the success outcomes, with and without the server\u2019s text',
      Object.entries(TABLE).every(([a, [, , , code, text]]) => done(a, code).text === text && done(a, code).tone === 'ok')
      && done('files_upload', 'uploaded', 'Uploaded to the folder.').text === 'Uploaded to the folder.');
    const failed = (code, message = '') => C.cardStatusText({ action: 'files_upload', status: 'failed', outcome: { code, message } });
    check('cardStatusText: name_taken and file_unavailable read as failures in the server\u2019s words',
      failed('name_taken').text === 'Not uploaded: a file of this name is already in the folder.' && failed('name_taken').tone === 'error'
      && failed('file_unavailable').text === 'Not uploaded: the file is no longer in this conversation.' && failed('file_unavailable').tone === 'error');
    const item = (type, status = 'needs_sign_in') => C.normalizeItem({ id: `x-${type}`, type, name: 'X', kind: 'personal', enabled: true, status });
    check('showsNotice: before the first sign-in of a Teams and a SharePoint entry too; not after, not for mcp',
      C.showsNotice(item('teams')) && C.showsNotice(item('sharepoint')) && C.showsNotice(item('outlook_mail'))
      && !C.showsNotice(item('teams', 'sign_in_expired')) && !C.showsNotice(item('mcp')) && !C.showsNotice(item('agent_tools')));
    check('partShowsNotice: a first sign-in of a Teams or SharePoint part shows the notice',
      C.partShowsNotice({ status: 'needs_sign_in', connector_type: 'teams' }) && C.partShowsNotice({ status: 'needs_sign_in', connector_type: 'sharepoint' })
      && !C.partShowsNotice({ status: 'sign_in_expired', connector_type: 'teams' }) && !C.partShowsNotice({ status: 'needs_sign_in', connector_type: 'mcp' }));
    check('visibleValue: a bidi override in a Teams or SharePoint field is made visible',
      C.normalizeCard(card('files_upload', { fields: [{ label: 'File name', value: 'report\u202Exslx.exe' }] })).fields[0].value === 'report\u202Exslx.exe'
      && C.visibleValue('report\u202Exslx.exe') === 'report[U+202E]xslx.exe');
  }

  console.log('\n== connectors (Teams, SharePoint): the cards ==');
  {
    for (const action of Object.keys(SHAPES)) {
      const [confirm, decline, declinedText, code, successText] = TABLE[action];
      const shape = SHAPES[action];
      const decided = [];
      const c = createConfirmCard(C.normalizeCard(card(action)), {
        conversationId: CID,
        decide: async (cid, id, d, digest) => { decided.push([cid, id, d, digest]); return card(action, { status: 'done', outcome: { code, message: '' } }); },
      });
      document.body.appendChild(c.el);
      const q = (s) => c.el.querySelector(s);
      const all = (s) => [...c.el.querySelectorAll(s)];
      check(`${action}: title, connector with its type, account and every field as text`,
        q('.cc-title').textContent === shape.title
        && q('.cc-source').textContent === `${shape.connector.name} \u00b7 ${C.typeLabel(shape.connector.type)}`
        && eq(all('.cc-field dt').map((n) => n.textContent), ['From account', ...shape.fields.map((f) => f.label)])
        && eq(all('.cc-field dd').slice(1).map((n) => n.textContent), shape.fields.map((f) => f.value)));
      check(`${action}: no markup anywhere`, !c.el.querySelector('b, strong, a, script, img') && q('.cc-body').children.length === 0);
      if (shape.body) {
        check(`${action}: the whole text in the Message block`, !q('.cc-body-wrap').hidden && q('.cc-body').textContent === shape.body && q('.cc-body-label').textContent.startsWith('Message ('));
      } else {
        check(`${action}: no Message block`, q('.cc-body-wrap').hidden);
      }
      const [dBtn, goBtn] = all('.cc-actions button');
      check(`${action}: "${decline}" and "${confirm}", plain buttons, neither focused nor a default action`,
        dBtn.textContent === decline && goBtn.textContent === confirm && !goBtn.hidden && goBtn.type === 'button' && dBtn.type === 'button'
        && !c.el.closest('form') && document.activeElement !== goBtn && document.activeElement !== dBtn && !goBtn.hasAttribute('autofocus'));
      goBtn.focus();
      goBtn.click();
      await tick();
      check(`${action}: confirmed once, the card reads "${successText}" and the focus moves to its status`,
        decided.length === 1 && eq(decided[0], [CID, IDS[action], 'confirm', 'd1']) && q('.cc-actions').hidden
        && q('.cc-status').textContent === successText && document.activeElement === q('.cc-status'));
      c.el.remove();

      const d = createConfirmCard(C.normalizeCard(card(action)), {
        conversationId: CID, decide: async () => card(action, { status: 'declined', outcome: null }),
      });
      document.body.appendChild(d.el);
      d.el.querySelector('.cc-decline').focus();
      d.el.querySelector('.cc-decline').click();
      await tick();
      check(`${action}: declined without the server\u2019s text reads "${declinedText}"; focus on the status`,
        d.el.querySelector('.cc-status').textContent === declinedText && d.el.querySelector('.cc-actions').hidden
        && document.activeElement === d.el.querySelector('.cc-status'));
      d.el.remove();
    }

    const taken = createConfirmCard(C.normalizeCard(card('files_upload', { status: 'failed', outcome: { code: 'name_taken', message: '' } })), { conversationId: CID });
    check('files_upload: a stored name_taken card is a failure without buttons',
      taken.el.classList.contains('status-failed') && taken.el.querySelector('.cc-actions').hidden
      && taken.el.querySelector('.cc-status').textContent === 'Not uploaded: a file of this name is already in the folder.'
      && taken.el.querySelector('.cc-status').classList.contains('tone-error'));
    const gone = createConfirmCard(C.normalizeCard(card('files_upload', { status: 'failed', outcome: { code: 'file_unavailable', message: 'Not uploaded: the file is no longer in this conversation.' } })), { conversationId: CID });
    check('files_upload: file_unavailable shows the server\u2019s text as a failure',
      gone.el.querySelector('.cc-status').textContent === 'Not uploaded: the file is no longer in this conversation.' && gone.el.querySelector('.cc-status').classList.contains('tone-error'));
    const bidi = createConfirmCard(C.normalizeCard(card('teams_post_message', { fields: [{ label: 'Channel', value: 'General\u202Etxt' }] })), { conversationId: CID });
    check('a field value with a bidi override shows [U+202E]', bidi.el.querySelectorAll('.cc-field dd')[1].textContent === 'General[U+202E]txt');

    const part = createConnectorPart({ type: 'connector', connector_id: 'k-teams', name: 'Team chat', status: 'needs_sign_in', connector_type: 'teams' }, { begin: () => ({}) });
    check('connector part: the notice before the first sign-in of a Teams entry',
      !part.el.querySelector('.cp-notice').hidden && part.el.querySelector('.cp-notice').textContent === NOTICE);
  }

  console.log('\n== connectors (Teams, SharePoint): the page ==');
  {
    const { createConnectorsPage } = await import('../static/chat/render/connectors.js');
    const state = {
      limits: { enabled: 10 },
      connectors: [
        { id: 'k-files', slug: 'team_files', type: 'sharepoint', name: 'Team files', description: '', audience: 'everyone', kind: 'personal', enabled: true, status: 'needs_sign_in', account: null, shares_sign_in: [] },
        { id: 'k-teams', slug: 'team_chat', type: 'teams', name: 'Team chat', description: '', audience: 'everyone', kind: 'personal', enabled: true, status: 'needs_sign_in', account: null, shares_sign_in: [] },
      ],
    };
    globalThis.fetch = fakeFetch({ 'GET /my/connectors': () => ({ body: state }) }, [], null);
    const host = document.createElement('div');
    document.body.appendChild(host);
    const page = createConnectorsPage(host, { notify: () => {}, begin: () => ({}) });
    await page.show();
    const row = (id) => host.querySelector(`.connector-row[data-id="${id}"]`);
    check('page: Teams and SharePoint rows carry their type labels',
      row('k-teams').querySelector('.connector-type').textContent === 'Microsoft Teams' && row('k-files').querySelector('.connector-type').textContent === 'SharePoint');
    check('page: the notice before the first sign-in of a Teams and a SharePoint entry',
      row('k-teams').querySelector('.connector-notice')?.textContent === NOTICE && row('k-files').querySelector('.connector-notice')?.textContent === NOTICE);
    page.hide();
    host.remove();
  }
}
