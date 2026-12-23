// The agent memory sections of the web chat suite (static/chat/memory.js,
// render/memory.js, render/memoryEditor.js, the `memory` part and its line in
// an answer, the sidebar's Memory link). Imported and run by
// tests/test_webchat_ui.mjs, which owns the jsdom window.

import { fakeFetch } from './webchat_channels_ui.mjs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

export async function runMemorySections({ check, eq }) {
  const M = await import('../static/chat/memory.js');

  console.log('\n== memory: pure helpers ==');
  {
    const answer = {
      enabled: true, limits: { notes: 50, content: 4000, title: 80 },
      scopes: [
        { scope: 'admin:btp-admin', kind: 'admin', name: 'btp-admin', exists: true, notes: [{ id: 'n3', title: 'Dev landscape', summary: 'acme-dev', updated_at: '2026-12-21T09:00:00Z', updated_by: 'agent' }] },
        { scope: 'shared', kind: 'shared', name: 'About me', exists: true, notes: [{ id: 'n1', title: 'Answers in English', summary: 'Tables', updated_at: '2026-12-22T08:00:00Z', updated_by: 'user' }] },
        { scope: 'mine:9', kind: 'mine', name: null, exists: false, notes: [] },
        { scope: 'admin:gone', kind: 'admin', name: 'old-agent', exists: false, notes: [{ id: 'n9', title: 'x' }] },
      ],
    };
    const m = M.normalizeMemory(answer);
    check('normalizeMemory: About me first, whatever the order of the answer', m.scopes[0].scope === 'shared' && m.scopes[0].title === M.TEXTS.about_me && m.scopes[1].scope === 'admin:btp-admin');
    check('normalizeMemory: an agent scope carries its name and kind', m.scopes[1].title === 'btp-admin' && m.scopes[1].kindLabel === 'Admin agent' && !m.scopes[1].gone);
    check('scopeView: exists false is labelled "Agent no longer exists" (without a name it is the title)',
      m.scopes[2].gone && m.scopes[2].title === M.TEXTS.gone && m.scopes[3].gone && m.scopes[3].title === 'old-agent');
    check('normalizeMemory: no shared scope in the answer still lists an empty About me', M.normalizeMemory({ scopes: [] }).scopes[0].scope === 'shared');
    check('normalizeMemory: the limits, the contract numbers as defaults', eq(M.normalizeMemory({}).limits, { notes: 50, title: 80, content: 4000 }) && M.normalizeMemory({ enabled: false }).enabled === false);
    check('totalNotes', M.totalNotes(m) === 3);
    check('byText: who wrote it last', M.byText('agent') === 'Saved by the agent' && M.byText('user') === 'Edited by you' && M.byText('x') === 'Saved by the agent');
    // counted as the server counts: the title in UTF-16 units, the content in code points
    const emoji = '\u{1F600}';
    check('validateNote: a title of 40 emoji passes (80 UTF-16 units), 41 do not', eq(M.validateNote({ title: emoji.repeat(40), content: 'x' }), {})
      && M.validateNote({ title: emoji.repeat(41), content: 'x' }).title === M.titleLengthText(80));
    check('validateNote: 81 characters of title are refused with a fixed text', M.validateNote({ title: 'a'.repeat(81), content: 'x' }).title === M.titleLengthText(80));
    check('validateNote: 4,000 emoji of content pass, 4,001 characters do not',
      eq(M.validateNote({ title: 't', content: emoji.repeat(4000) }), {}) && M.validateNote({ title: 't', content: 'a'.repeat(4001) }).content === M.contentLengthText(4000));
    check('validateNote: blank title and content are refused', eq(Object.keys(M.validateNote({ title: '  ', content: '\n' })).sort(), ['content', 'title']));
    check('validateNote: a title is one line; the content may hold line breaks and tabs, not other controls',
      M.validateNote({ title: 'a\nb', content: 'x' }).title === M.TEXTS.title_control && eq(M.validateNote({ title: 't', content: 'a\n\tb' }), {})
      && M.validateNote({ title: 't', content: 'a\u0007b' }).content === M.TEXTS.control);
    check('bodies: exactly the keys of the contract, as typed', eq(M.newNoteBody('shared', { title: ' T ', content: 'C', x: 1 }), { scope: 'shared', title: ' T ', content: 'C' })
      && eq(M.noteBody({ title: 'T', content: 'C', scope: 'x' }), { title: 'T', content: 'C' }));
    check('memoryHash / parseMemoryHash', M.memoryHash() === '#/memory' && M.memoryHash('a b') === '#/memory?note=a%20b'
      && eq(M.parseMemoryHash('#/memory'), { note: null }) && eq(M.parseMemoryHash('#/memory?note=a%20b'), { note: 'a b' })
      && M.parseMemoryHash('#/memoryx') === null && M.parseMemoryHash('#/routines') === null);
    check('memoryLine: saved links the note, deleted does not', eq(M.memoryLine({ action: 'saved', note_id: 'n1', title: 'T' }), { lead: 'Saved to memory: ', title: 'T', link: '#/memory?note=n1' })
      && eq(M.memoryLine({ action: 'deleted', note_id: 'n1', title: 'T' }), { lead: 'Removed from memory: ', title: 'T', link: null }));
    check('memoryLine: a save to "About me" says it reaches all agents; an agent save and a removal do not',
      M.memoryLine({ action: 'saved', note_id: 'n1', title: 'T', scope: 'shared' }).lead === 'Saved to memory (About me, used by all your agents): '
      && M.memoryLine({ action: 'saved', note_id: 'n1', title: 'T', scope: 'admin:btp-admin' }).lead === 'Saved to memory: '
      && M.memoryLine({ action: 'deleted', note_id: 'n1', title: 'T', scope: 'shared' }).lead === 'Removed from memory: ');
    // m1: `active`
    const act = (over) => M.scopeView({ scope: 'admin:x', kind: 'admin', name: 'x', exists: true, notes: [], ...over });
    check('scopeView: active false -> inactive, with the fixed hint as its line', act({ active: false }).inactive === true
      && act({ active: false }).sub === 'This agent does not use memory for you at the moment. You can still read, edit and delete these notes.');
    check('scopeView: a scope without `active` (or active true) counts as active', act({}).inactive === false && act({ active: true }).inactive === false && act({}).sub === M.TEXTS.agent_sub);
    check('scopeView: a gone agent is "gone", not "inactive"; About me is never inactive',
      act({ exists: false, active: false }).gone && !act({ exists: false, active: false }).inactive
      && M.scopeView({ scope: 'shared', kind: 'shared', active: false, notes: [] }).inactive === false);
    // the context view lists the memory tools as {kind: "memory"}: a group of their own
    const { contextViewModel } = await import('../static/chat/state.js');
    const ctx = contextViewModel({ tools: [{ kind: 'document', name: 'create_word_document' }, { kind: 'memory', name: 'memory_list' }, { kind: 'memory', name: 'memory_save' }] });
    check('context view: the memory tools get a group "Memory", not "Document tools"', eq(ctx.tools.map((g) => [g.kind, g.label, g.items.map((t) => t.name)]), [
      ['document', 'Document tools', ['create_word_document']], ['memory', 'Memory', ['memory_list', 'memory_save']]]));
    check('scopeQuery: an admin name with spaces goes out as one encoded value', M.scopeQuery('admin:ABAP Development Agent') === '?scope=admin%3AABAP%20Development%20Agent');
    // M2: the delete question claims only what the backend does
    check('deleteNoteText: the note is deleted and agents no longer get it, nothing more',
      M.deleteNoteText('Role') === '“Role” is deleted. Agents no longer get it.' && !/again|never|everywhere/i.test(M.deleteNoteText('Role')));
  }

  console.log('\n== memory: the part and its line in an answer ==');
  {
    const { applyEvent, applyStreamEvent, newAssistantMessage } = await import('../static/chat/state.js');
    const { createMessageList } = await import('../static/chat/render/messages.js');
    let a = newAssistantMessage();
    a = applyEvent(a, { type: 'memory', data: { action: 'saved', note_id: 7, title: 'Prefers tables', scope: 'shared' } });
    a = applyEvent(a, { type: 'memory', data: { action: 'deleted', note_id: 'n2', title: 'Old system', scope: 'admin:btp-admin' } });
    const same = applyEvent(a, { type: 'memory', data: { action: 'forgot', note_id: 'x', title: 'x' } });
    check('memory event -> a memory part {action, note_id, title, scope}', eq(a.parts, [
      { type: 'memory', action: 'saved', note_id: '7', title: 'Prefers tables', scope: 'shared' },
      { type: 'memory', action: 'deleted', note_id: 'n2', title: 'Old system', scope: 'admin:btp-admin' }]));
    check('memory event with an unknown action is ignored', same === a);
    const conv = { id: 'c1', messages: [{ id: 'u', role: 'user', content: 'hi' }, newAssistantMessage()] };
    const aid = conv.messages[1].id;
    const c2 = applyStreamEvent(conv, 'u', aid, { type: 'memory', data: { action: 'saved', note_id: 'n5', title: 'T', scope: 'mine:1' } });
    check('applyStreamEvent passes the memory event to the answer', c2.messages[1].parts.some((p) => p.type === 'memory' && p.note_id === 'n5'));

    // the line: live and from stored parts (a reload) look the same
    const box = document.createElement('div');
    box.className = 'log';
    const col = document.createElement('div');
    box.appendChild(col);
    document.body.appendChild(box);
    const list = createMessageList(col, {});
    const evil = '<img src=x onerror=alert(1)>';
    const stored = { id: 'm1', role: 'assistant', status: 'done', content: 'Noted.', files: [],
      parts: [{ type: 'text', text: 'Noted.' }, { type: 'memory', action: 'saved', note_id: 'n1', title: evil, scope: 'admin:btp-admin' },
        { type: 'memory', action: 'deleted', note_id: 'n2', title: 'Old system', scope: 'shared' }] };
    list.render({ id: 'c', messages: [{ id: 'u1', role: 'user', content: 'Remember that I like tables', files: [] }, stored] });
    const lines = [...col.querySelectorAll('.memory-line')];
    check('stored parts: one line per memory part, in the answer\'s activity', lines.length === 2 && lines[0].closest('.activity-slot'));
    check('saved: "Saved to memory: <title>", the title as text, never markup',
      lines[0].textContent === `Saved to memory: ${evil}` && !col.querySelector('.memory-line img'));
    const link = lines[0].querySelector('a.memory-title');
    check('saved: the title is a link that opens the Memory page on that note', link && link.getAttribute('href') === '#/memory?note=n1');
    check('deleted: "Removed from memory: <title>", no link', lines[1].textContent === 'Removed from memory: Old system' && !lines[1].querySelector('a'));
    check('the lines are seen while the activity strip is folded (not inside the <details>)', !lines[0].closest('details'));
    // live: the event arrives while the turn runs
    const live = { id: 'm2', role: 'assistant', status: 'running', content: '', files: [], parts: [] };
    list.render({ id: 'c', messages: [live] }, { live: true });
    check('live: no line before the event', !col.querySelector('.memory-line'));
    const after = applyEvent(live, { type: 'memory', data: { action: 'saved', note_id: 'n8', title: 'Works on acme-dev', scope: 'shared' } });
    list.render({ id: 'c', messages: [after] }, { live: true });
    check('live: a save to About me appears with the event, worded apart and marked "shared"',
      col.querySelector('.memory-line')?.textContent === 'Saved to memory (About me, used by all your agents): Works on acme-dev'
      && col.querySelector('.memory-line').classList.contains('shared') && !lines[0].classList.contains('shared'));
    box.remove();
  }

  console.log('\n== memory: the page ==');
  {
    const { createMemoryPage } = await import('../static/chat/render/memory.js');
    const offset = () => 60;
    const now = () => new Date('2026-12-22T10:00:00Z');
    const note = (over = {}) => ({ id: 'n1', title: 'Answers in English', summary: 'With tables where it helps.', updated_at: '2026-12-22T08:00:00Z', updated_by: 'agent', ...over });
    let memory;
    const reset = () => {
      memory = {
        enabled: true, limits: { notes: 50, content: 4000, title: 80 },
        scopes: [
          { scope: 'shared', kind: 'shared', name: 'About me', exists: true, notes: [note(), note({ id: 'n2', title: 'Role', summary: 'Platform admin', updated_by: 'user' })] },
          { scope: 'admin:btp-admin', kind: 'admin', name: 'btp-admin', exists: true, notes: [note({ id: 'n3', title: 'Dev landscape' })] },
          { scope: 'admin:old', kind: 'admin', name: 'old-agent', exists: false, notes: [note({ id: 'n4', title: 'Stale' })] },
        ],
      };
    };
    reset();
    const calls = [];
    const routes = {
      'GET /my/memory': () => ({ body: memory }),
      'GET /my/memory/notes/n3': { body: { id: 'n3', scope: 'admin:btp-admin', title: 'Dev landscape', content: 'The dev landscape is acme-dev.\nUse it by default.', updated_at: '2026-12-21T09:00:00Z', updated_by: 'agent' } },
      'GET /my/memory/notes/n1': { body: { id: 'n1', scope: 'shared', title: 'Answers in English', content: 'Answer in English, with tables.', updated_at: '2026-12-22T08:00:00Z', updated_by: 'agent' } },
    };
    globalThis.fetch = fakeFetch(routes, calls, null);
    const notes = [];
    const root = document.createElement('section');
    document.body.appendChild(root);
    const page = createMemoryPage(root, { notify: (t, k) => notes.push([t, k || 'info']), now, offset });
    await page.show();
    await tick();
    const sections = () => [...root.querySelectorAll('section.memory-scope')];
    const rowsOf = (i) => [...sections()[i].querySelectorAll('li.memory-row')];
    check('load: GET /my/memory with X-Requested-With', calls.some((c) => c.path === '/my/memory' && c.headers['X-Requested-With'] === 'XMLHttpRequest'));
    check('About me first, then one section per agent with its name', sections().length === 3 && sections()[0].querySelector('h3').textContent === 'About me'
      && sections()[1].querySelector('h3').textContent.startsWith('btp-admin'));
    check('a gone agent: "Agent no longer exists"', sections()[2].textContent.includes(M.TEXTS.gone) && sections()[2].classList.contains('gone'));
    check('a count "n of 50" per scope', sections()[0].querySelector('.section-count').textContent === '2 of 50' && sections()[1].querySelector('.section-count').textContent === '1 of 50');
    const r0 = rowsOf(0);
    check('a row: title, summary, who wrote it last and when', r0[0].querySelector('.memory-open').textContent === 'Answers in English'
      && r0[0].querySelector('.memory-summary').textContent === 'With tables where it helps.'
      && r0[0].querySelector('.memory-by').textContent === 'Saved by the agent' && r0[1].querySelector('.memory-by').textContent === 'Edited by you'
      && r0[0].querySelector('.memory-when').textContent === 'Today at 09:00');
    check('the switch shows the setting; no off hint while on', root.querySelector('input.memory-toggle').checked && root.querySelector('.memory-off').hidden);

    // server strings are text
    memory.scopes[1].name = '<b>bold</b>';
    memory.scopes[1].notes[0].title = '<img src=x onerror=alert(1)>';
    await page.load();
    check('names and titles from the server are text, never markup', !root.querySelector('.memory-list img') && !root.querySelector('.memory-list b')
      && sections()[1].querySelector('h3').textContent.startsWith('<b>bold</b>'));
    reset();
    await page.load();

    // the switch
    routes['PUT /my/memory/settings'] = ({ body }) => ({ body: { enabled: body.enabled } });
    calls.length = 0;
    root.querySelector('input.memory-toggle').click();
    await tick();
    const put = calls.find((c) => c.method === 'PUT');
    check('switch off: PUT /my/memory/settings {enabled: false}', put && put.path === '/my/memory/settings' && eq(put.body, { enabled: false }));
    check('switch off: the hint says what that means', !root.querySelector('.memory-off').hidden && root.querySelector('input.memory-toggle').checked === false);
    routes['PUT /my/memory/settings'] = { status: 422, body: { detail: [{ loc: ['body', 'enabled'], msg: 'enabled: must be a boolean', type: 'value_error' }] } };
    notes.length = 0;
    root.querySelector('input.memory-toggle').click();
    await tick();
    check('switch refused: the server text, the switch back', notes.some(([t, k]) => t === 'enabled: must be a boolean' && k === 'error') && root.querySelector('input.memory-toggle').checked === false);
    memory.enabled = true;
    await page.load();

    // opening a note loads its content into the editor
    const dlg = () => [...document.querySelectorAll('dialog.panel.memory-editor')].at(-1);
    const q = (sel) => dlg().querySelector(sel);
    rowsOf(1)[0].querySelector('.memory-open').click();
    await tick();
    check('open: GET /my/memory/notes/n3, title and content in the editor', calls.some((c) => c.path === '/my/memory/notes/n3') && dlg().open
      && q('input.memory-title-input').value === 'Dev landscape' && q('textarea.memory-content').value.startsWith('The dev landscape'));
    check('open: the scope and who wrote it last', q('.memory-scope-name').textContent === 'btp-admin' && q('.memory-meta').textContent.startsWith('Saved by the agent'));
    check('open: the counters', q('.memory-title-field .counter').textContent === '13 / 80');
    q('input.memory-title-input').value = '\u{1F600}'.repeat(3);
    q('input.memory-title-input').dispatchEvent(new window.Event('input'));
    q('textarea.memory-content').value = '\u{1F600}'.repeat(3);
    q('textarea.memory-content').dispatchEvent(new window.Event('input'));
    check('the title counter counts UTF-16 units, the content counter code points',
      q('.memory-title-field .counter').textContent === '6 / 80' && q('.memory-content-field .counter').textContent === '3 / 4,000');
    // save
    q('input.memory-title-input').value = '';
    calls.length = 0;
    q('form').requestSubmit();
    await tick();
    check('save: a blank title is refused with a fixed text, nothing sent', calls.length === 0 && q('.memory-title-field .field-error').textContent === M.TEXTS.title);
    q('input.memory-title-input').value = 'Dev landscape \u{1F600}';
    // the backend's rule refusals are a string detail (a body of the wrong shape is a detail[] list: see the switch above)
    routes['PUT /my/memory/notes/n3'] = { status: 422, body: { detail: 'content: must be at most 4,000 characters' } };
    q('form').requestSubmit();
    await tick();
    const put2 = calls.find((c) => c.method === 'PUT');
    check('save: PUT /my/memory/notes/n3 with {title, content} as typed', put2 && put2.path === '/my/memory/notes/n3' && eq(Object.keys(put2.body), ['title', 'content']) && put2.body.title === 'Dev landscape \u{1F600}');
    check('save refused: the server\'s detail in the error line, the editor stays open', dlg().open && q('.form-error').textContent === 'content: must be at most 4,000 characters' && !q('.form-error').hidden);
    routes['PUT /my/memory/notes/n3'] = { body: { id: 'n3', scope: 'admin:btp-admin', title: 'Dev landscape', content: 'x', updated_at: '2026-12-22T10:00:00Z', updated_by: 'user' } };
    calls.length = 0;
    q('form').requestSubmit();
    await tick();
    check('save: 200 closes the editor and reloads the list', !dlg().open && notes.some(([t]) => t === M.TEXTS.saved) && calls.some((c) => c.method === 'GET' && c.path === '/my/memory'));

    // delete from the editor, asked first
    const confirmDlg = () => [...document.querySelectorAll('dialog.confirm.memory-confirm')].at(-1);
    rowsOf(0)[0].querySelector('.memory-open').click();
    await tick();
    q('button.memory-delete').click();
    check('editor Delete asks first, naming the note', confirmDlg().open && confirmDlg().textContent.includes('Answers in English'));
    check('editor Delete: the question claims only that the note goes and agents no longer get it',
      confirmDlg().querySelector('p').textContent === M.deleteNoteText('Answers in English'));
    calls.length = 0;
    confirmDlg().querySelector('button.btn:not(.danger)').click();
    await tick();
    check('Cancel deletes nothing; the editor stays', !confirmDlg().open && dlg().open && !calls.some((c) => c.method === 'DELETE'));
    q('button.memory-delete').click();
    routes['DELETE /my/memory/notes/n1'] = { status: 204, body: null };
    confirmDlg().querySelector('button.btn.danger').click();
    await tick();
    check('OK: DELETE /my/memory/notes/n1, the editor closes', calls.some((c) => c.method === 'DELETE' && c.path === '/my/memory/notes/n1') && !dlg().open && notes.some(([t]) => t === M.TEXTS.deleted));

    // a note deleted since the list was read: the 404 is the page's message line, not a toast
    routes['GET /my/memory/notes/n2'] = { status: 404, body: { detail: 'No such note' } };
    notes.length = 0;
    rowsOf(0)[1].querySelector('.memory-open').click();
    await tick();
    const msg = () => root.querySelector('.memory-message');
    check('open a deleted note: 404 closes the editor and says "This note no longer exists." on the page, no toast',
      !dlg().open && !msg().hidden && msg().textContent === 'This note no longer exists.' && msg().textContent === M.TEXTS.note_gone
      && !notes.some(([t]) => t === 'No such note'));
    rowsOf(0)[0].querySelector('.memory-open').click();
    await tick();
    check('the message line goes once another note is opened', msg().hidden);
    dlg().close();

    // add a note
    sections()[0].querySelector('button.memory-add').click();
    await tick();
    check('Add a note: an empty editor for that scope', dlg().open && q('.memory-scope-name').textContent === 'About me' && q('input.memory-title-input').value === '' && q('button.memory-delete').hidden);
    q('input.memory-title-input').value = 'Time zone';
    q('textarea.memory-content').value = 'Central European Time.';
    routes['POST /my/memory/notes'] = { status: 409, body: { detail: 'This memory is full (50 notes)' } };
    calls.length = 0;
    q('form').requestSubmit();
    await tick();
    const post = calls.find((c) => c.method === 'POST');
    check('Add: POST /my/memory/notes {scope, title, content}', post && post.path === '/my/memory/notes' && eq(post.body, { scope: 'shared', title: 'Time zone', content: 'Central European Time.' }));
    check('Add refused 409: the server text "This memory is full (50 notes)"', q('.form-error').textContent === 'This memory is full (50 notes)' && dlg().open);
    routes['POST /my/memory/notes'] = { status: 201, body: { id: 'n7', scope: 'shared', title: 'Time zone', content: 'Central European Time.', updated_at: '2026-12-22T10:00:00Z', updated_by: 'user' } };
    q('form').requestSubmit();
    await tick();
    check('Add: 201 closes the editor', !dlg().open && notes.some(([t]) => t === M.TEXTS.created));
    // the agent stopped using memory between the list and the save: the real route's string 422
    sections()[1].querySelector('button.memory-add').click();
    await tick();
    q('input.memory-title-input').value = 'Report day';
    q('textarea.memory-content').value = 'Monday.';
    routes['POST /my/memory/notes'] = { status: 422, body: { detail: 'scope: not a memory you can write to' } };
    q('form').requestSubmit();
    await tick();
    check('Add refused 422 (not writable): the server text in the error line, the editor stays open',
      dlg().open && q('.form-error').textContent === 'scope: not a memory you can write to');
    dlg().close();

    // m1: a scope whose agent does not use memory for the user now
    memory.scopes[1].active = false;
    await page.load();
    const inact = sections()[1];
    check('active false: the section is marked and says why, with the fixed hint',
      inact.classList.contains('inactive') && inact.querySelector('.memory-sub').textContent === 'This agent does not use memory for you at the moment. You can still read, edit and delete these notes.');
    check('active false: Add a note is disabled and described by that hint; the notes can still be opened and deleted',
      inact.querySelector('button.memory-add').disabled && inact.querySelector('button.memory-add').getAttribute('aria-describedby') === inact.querySelector('.memory-sub').id
      && !inact.querySelector('.memory-open').disabled && !inact.querySelector('.memory-delete-btn').disabled && !inact.querySelector('button.memory-forget-scope').disabled);
    inact.querySelector('.memory-delete-btn').click();
    check('row Delete: the same question as the editor\'s', confirmDlg().open && confirmDlg().querySelector('p').textContent === M.deleteNoteText('Dev landscape'));
    confirmDlg().querySelector('button.btn:not(.danger)').click();
    delete memory.scopes[1].active;
    await page.load();
    check('no `active` key: the section counts as active', !sections()[1].classList.contains('inactive') && !sections()[1].querySelector('button.memory-add').disabled);

    // the limit: Add disabled with a hint
    memory.scopes[0].notes = Array.from({ length: 50 }, (_, i) => note({ id: `f${i}`, title: `Note ${i}` }));
    await page.load();
    const add = sections()[0].querySelector('button.memory-add');
    check('at 50 notes: "50 of 50", Add disabled with the hint', sections()[0].querySelector('.section-count').textContent === '50 of 50' && add.disabled
      && sections()[0].querySelector('.memory-full').textContent === M.fullText(50) && add.getAttribute('aria-describedby') === sections()[0].querySelector('.memory-full').id);
    check('below the limit, Add is enabled and there is no hint', !sections()[1].querySelector('button.memory-add').disabled && !sections()[1].querySelector('.memory-full'));
    reset();
    await page.load();

    // per scope: delete these notes
    sections()[1].querySelector('button.memory-forget-scope').click();
    check('Delete these notes asks first', confirmDlg().open && confirmDlg().textContent.includes('btp-admin'));
    routes['DELETE /my/memory?scope=admin%3Abtp-admin'] = { status: 204, body: null };
    calls.length = 0;
    confirmDlg().querySelector('button.btn.danger').click();
    await tick();
    check('OK: DELETE /my/memory?scope=admin:btp-admin', calls.some((c) => c.method === 'DELETE' && c.path === '/my/memory?scope=admin%3Abtp-admin'));

    // forget everything
    root.querySelector('button.memory-forget').click();
    check('Forget everything asks first', confirmDlg().open && confirmDlg().querySelector('h3').textContent === M.TEXTS.forget_title);
    routes['DELETE /my/memory'] = { status: 204, body: null };
    calls.length = 0;
    confirmDlg().querySelector('button.btn.danger').click();
    await tick();
    check('OK: DELETE /my/memory (no scope)', calls.some((c) => c.method === 'DELETE' && c.path === '/my/memory'));
    memory.scopes = [{ scope: 'shared', kind: 'shared', notes: [] }];
    await page.load();
    check('nothing left: Forget everything disabled, About me says no notes', root.querySelector('button.memory-forget').disabled && sections()[0].textContent.includes(M.TEXTS.empty));
    reset();

    // show(noteId): the link of a saved line opens that note
    page.hide();
    calls.length = 0;
    await page.show('n3');
    await tick();
    check('show(noteId): the list, then the note in the editor', calls.findIndex((c) => c.path === '/my/memory') < calls.findIndex((c) => c.path === '/my/memory/notes/n3') && dlg().open
      && q('input.memory-title-input').value === 'Dev landscape');
    page.hide();
    check('hide: an open editor is closed', !dlg().open);
    // the link of a "Saved to memory" line whose note was deleted since: no request for it (no 404 in the console)
    calls.length = 0;
    notes.length = 0;
    await page.show('deleted-since');
    await tick();
    check('show(id of a note that is gone): the list is read, the note is not requested, the editor stays closed',
      calls.some((c) => c.path === '/my/memory') && !calls.some((c) => c.path.startsWith('/my/memory/notes/')) && !dlg().open);
    check('show(id of a note that is gone): "This note no longer exists." in the page\'s message line, no toast',
      !root.querySelector('.memory-message').hidden && root.querySelector('.memory-message').textContent === 'This note no longer exists.' && notes.length === 0);
    page.hide();
    await page.show();
    check('show() without a note: no message line', root.querySelector('.memory-message').hidden);
    page.hide();
    routes['GET /my/memory'] = { status: 500, body: { detail: 'boom' } };
    await page.show();
    check('load failure: a fixed text and Try again', root.querySelector('.page-error')?.textContent === M.TEXTS.load_failed);
    page.hide();
    root.remove();

    // O1: deleting a personal agent says its memory notes go too, only when memory is on
    {
      const { createAgentsPage } = await import('../static/chat/render/agents.js');
      const { createAgentEditor } = await import('../static/chat/render/agentEditor.js');
      globalThis.fetch = async (url) => {
        const body = String(url).includes('/my/agents') ? [{ id: 'a1', name: 'Quota watcher', description: '', instructions: 'Do', skills: [], consults: [], tools: [], model: null, tier: 'basic' }]
          : String(url).includes('/catalog') ? { agents: [], skills: [], tool_sources: [] } : [];
        return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => body };
      };
      const editor = createAgentEditor({ notify: () => {}, onSaved: () => {} });
      const question = async (memoryOn) => {
        const host = document.createElement('div');
        document.body.appendChild(host);
        const p = createAgentsPage(host, { editor, notify: () => {}, onChat: () => {}, onChanged: () => {}, getModels: () => [], isDeveloper: () => false, memoryOn: () => memoryOn });
        await p.load();
        [...host.querySelectorAll('.list-section.mine .row button')].find((b) => b.textContent === 'Delete').click();
        const dlg = [...document.querySelectorAll('dialog.confirm')].find((d) => d.open && d.querySelector('h3')?.textContent === 'Delete this agent?');
        const text = dlg?.querySelector('p').textContent;
        dlg?.close();
        host.remove();
        return text;
      };
      const on = await question(true);
      const off = await question(false);
      check('Delete a personal agent, memory on: the question says its memory notes are deleted too',
        on === '“Quota watcher” is removed, and its memory notes are deleted too. Conversations that used it continue with the orchestrator.');
      check('Delete a personal agent, memory off: the question is unchanged', off === '“Quota watcher” is removed. Conversations that used it continue with the orchestrator.');
    }

    // the sidebar: the Memory link only when /me says memory
    const { createSidebar } = await import('../static/chat/render/sidebar.js');
    const sbRoot = document.createElement('nav');
    document.body.appendChild(sbRoot);
    const hits = [];
    const sb = createSidebar(sbRoot, { onMemory: () => hits.push('memory') });
    const base = { conversations: [], query: '', currentId: null, principal: 'p', view: 'chat' };
    const link = () => sbRoot.querySelector('a.sb-link[href="#/memory"]');
    sb.render({ ...base });
    check('sidebar: Memory hidden unless /me says memory', link() && link().hidden);
    sb.render({ ...base, memory: true, view: 'memory' });
    check('sidebar: Memory shown, current on the page', !link().hidden && link().getAttribute('aria-current') === 'page');
    link().click();
    check('sidebar: Memory calls onMemory', eq(hits, ['memory']));
    sbRoot.remove();
  }
}
