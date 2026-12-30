// The team channels sections of the web chat suite (static/chat/channels.js,
// mentionPicker.js, render/channelView.js, render/channelMembers.js, the
// sidebar's Channels section). Imported and run by tests/test_webchat_ui.mjs,
// which owns the jsdom window; kept apart so neither file passes 1,000 lines.

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

/** A fake fetch: routes "METHOD /path" to {status, body} or a function; records every call. */
export function fakeFetch(routes, calls, streams) {
  return async (url, init = {}) => {
    const method = init.method || 'GET';
    const path = String(url).replace('/chat/api', '');
    let body;
    if (init.body instanceof FormData) body = Object.fromEntries([...init.body.entries()].map(([k, v]) => [k, typeof v === 'string' ? v : `file:${v.name}`]));
    else if (init.body) body = JSON.parse(init.body);
    calls.push({ method, path, body, headers: init.headers || {} });
    if (path.endsWith('/stream')) {
      const s = streams.next(init.signal);
      return { ok: true, status: 200, headers: { get: () => 'text/event-stream' }, body: s.body };
    }
    const key = `${method} ${path}`;
    let r = routes[key];
    if (!r) {
      const k = Object.keys(routes).find((x) => x.endsWith('*') && key.startsWith(x.slice(0, -1)));
      r = k ? routes[k] : { status: 200, body: {} };
    }
    const { status = 200, body: out = {} } = typeof r === 'function' ? r({ method, path, body }) : r;
    return {
      ok: status < 300, status, headers: { get: () => 'application/json' },
      json: async () => out, text: async () => JSON.stringify(out),
    };
  };
}

/** Controllable SSE bodies: `push(event, data)` writes one frame to the open stream. */
export function streamHub() {
  const enc = new TextEncoder();
  const open = [];
  return {
    opened: () => open.length,
    signals: [],
    next(signal) {
      this.signals.push(signal);
      const queue = [];
      let wake = null;
      let ended = false;
      const s = {
        write(text) { queue.push(enc.encode(text)); wake?.(); },
        end() { ended = true; wake?.(); },
        body: {
          getReader: () => ({
            read: async () => {
              for (;;) {
                if (queue.length) return { value: queue.shift(), done: false };
                if (ended || signal?.aborted) return { value: undefined, done: true };
                await new Promise((r) => { wake = r; signal?.addEventListener('abort', r, { once: true }); });
                wake = null;
              }
            },
          }),
        },
      };
      open.push(s);
      return s;
    },
    push(event, data) { open.at(-1).write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`); },
    end() { open.at(-1).end(); },
  };
}

export async function runChannelSections({ check, eq, dom }) {
  const C = await import('../static/chat/channels.js');

  console.log('\n== channels: pure helpers ==');
  {
    check('mentionQuery: an @ at the start or after a space, the query up to the caret',
      eq(C.mentionQuery('@bt', 3), { start: 0, query: 'bt' }) && eq(C.mentionQuery('ask @btp', 8), { start: 4, query: 'btp' })
      && eq(C.mentionQuery('ask @', 5), { start: 4, query: '' }));
    check('mentionQuery: no mention in an e-mail address, after a space or without an @',
      C.mentionQuery('mail a@b', 8) === null && C.mentionQuery('@btp now', 8) === null && C.mentionQuery('hello', 5) === null);
    check('mentionQuery: the caret decides (a mention before the caret only)', eq(C.mentionQuery('@btp x', 4), { start: 0, query: 'btp' }));
    // the server's rule (channel_rules.parse_mentions): an @ at the start or after whitespace only
    check('mentionQuery: no picker after a bracket or a letter (the server would not run it)',
      C.mentionQuery('(@bt', 4) === null && C.mentionQuery('[@bt', 4) === null && C.mentionQuery('{@bt', 4) === null && C.mentionQuery('a@bt', 4) === null);
    check('mentionQuery: after a newline or a tab, and at the start',
      eq(C.mentionQuery('hi\n@bt', 6), { start: 3, query: 'bt' }) && eq(C.mentionQuery('hi\t@bt', 6), { start: 3, query: 'bt' }) && eq(C.mentionQuery('@', 1), { start: 0, query: '' }));
    const seg = (t) => C.mentionSegments(t, ['x', 'btp-admin']).filter((s) => s.mention).map((s) => s.text);
    check('mentionSegments: "(@x" and "a@x" are no mention', eq(seg('(@x please'), []) && eq(seg('a@x'), []) && eq(seg('[@btp-admin]'), []));
    check('mentionSegments: a name continued by a Unicode letter, digit, _ or - is no mention',
      eq(seg('@xé'), []) && eq(seg('@x\u4e2d'), []) && eq(seg('@x\u0661'), []) && eq(seg('@x_1'), []) && eq(seg('@x-y'), []));
    check('mentionSegments: punctuation ends the name; at the start and after a newline',
      eq(seg('@x, done'), ['@x']) && eq(seg('@x.'), ['@x']) && eq(seg('@X'), ['@X']) && eq(seg('ok\n@x'), ['@x'])
      && eq(seg('ok\u00a0@btp-admin go'), ['@btp-admin']));
    const agents = [{ name: 'btp-admin' }, { name: 'entitlement-analyst' }, { name: 'sap-orders' }];
    check('matchAgents: prefix first, then contains, case-insensitive',
      eq(C.matchAgents(agents, 'E').map((a) => a.name), ['entitlement-analyst', 'sap-orders'])
      && eq(C.matchAgents(agents, 'SAP').map((a) => a.name), ['sap-orders']) && C.matchAgents(agents, '').length === 3
      && C.matchAgents(agents, 'zzz').length === 0);
    check('applyMention: replaces the token with "@name " and moves the caret',
      eq(C.applyMention('hi @bt', 3, 6, 'btp-admin'), { text: 'hi @btp-admin ', caret: 14 })
      && eq(C.applyMention('@bt please', 0, 3, 'btp-admin'), { text: '@btp-admin please', caret: 11 }));
    check('mentionSegments: known agents only, exact and case-insensitive, never inside a word',
      eq(C.mentionSegments('Hi @BTP-admin and @nobody, mail x@btp-admin', ['btp-admin']),
        [{ text: 'Hi ', mention: false }, { text: '@BTP-admin', mention: true }, { text: ' and @nobody, mail x@btp-admin', mention: false }])
      && eq(C.mentionSegments('@btp-adminx', ['btp-admin']), [{ text: '@btp-adminx', mention: false }]));
    const ms = [{ id: 1, agent: 'btp-admin', status: 'running' }, { id: 2, agent: 'sap-orders', status: 'awaiting_confirm' },
      { id: 3, agent: 'entitlement-analyst', status: 'queued' }, { id: 4, agent: 'x', status: 'done' }];
    check('queueText: "Running: @x · Waiting: @y, @z", the waiting-for-confirmation one said',
      C.queueText(ms) === 'Running: @btp-admin \u00b7 Waiting: @sap-orders (waiting for confirmation), @entitlement-analyst');
    check('queueText: empty when nothing runs or waits', C.queueText([{ status: 'done' }]) === '' && C.queueText(null) === '');
    check('handOffText: "@x handed this to @y", nothing for a person\'s own mention',
      C.handOffText({ agent: 'sap-orders', handed_off_by: 'btp-admin' }) === '@btp-admin handed this to @sap-orders'
      && C.handOffText({ agent: 'a', handed_off_by: null }) === '' && C.handOffText({ agent: 'a', handed_off_by: 7 }) === '' && C.handOffText(null) === '');
    check('outcomeText: the two outcomes with their own status only',
      C.outcomeText({ status: 'skipped', error: 'too_many_waiting' }) === 'Too many mentions waiting for confirmation'
      && C.outcomeText({ status: 'failed', error: 'credential_required' }) === 'Sign in again: this request expired'
      && C.outcomeText({ status: 'failed', error: 'too_many_waiting' }) === '' && C.outcomeText({ status: 'skipped', error: 'not_member' }) === ''
      && C.outcomeText({ status: 'skipped' }) === '');
    const ended = [{ id: 'a', agent: 'x', status: 'skipped', error: 'too_many_waiting' }, { id: 'b', agent: 'y', status: 'failed', error: 'credential_required' },
      { id: 'c', agent: 'z', status: 'queued', handed_off_by: 'x' }];
    check('queueText: hand-off named, outcomes as "Not run", only the watched ones',
      C.queueText(ended) === 'Waiting: @z (handed off by @x) \u00b7 Not run: @x (Too many mentions waiting for confirmation), @y (Sign in again: this request expired)'
      && C.queueText(ended, new Set(['b'])) === 'Waiting: @z (handed off by @x) \u00b7 Not run: @y (Sign in again: this request expired)'
      && C.queueText(ended.slice(0, 2), new Set()) === '');
    check('queueText: at most 3 outcomes, the newest', C.queueText(['1', '2', '3', '4'].map((id) => ({ id, agent: `a${id}`, status: 'skipped', error: 'too_many_waiting' })))
      .startsWith('Not run: @a2 '));
    check('confirmText: the agent acts in SAP as you (read and change), the member count',
      C.confirmText('sap-orders', 3) === '@sap-orders acts in SAP as you (it may read and change data); its answer is visible to all 3 members. Run?'
      && C.confirmText('x', 1).includes('visible to all members') && !C.confirmText('x', 2).includes('reads SAP'));
    check('outcomeText: stopped, timed out and too many open, worded with fixed texts',
      C.outcomeText({ status: 'failed', error: 'canceled' }) === 'Stopped'
      && C.outcomeText({ status: 'failed', error: 'timeout' }) === 'Stopped: it took longer than 10 minutes'
      && C.outcomeText({ status: 'skipped', error: 'too_many_open' }) === 'Too many mentions are open in this channel'
      && C.outcomeText({ status: 'skipped', error: 'canceled' }) === '' && C.stoppedText('timeout') === 'Stopped: it took longer than 10 minutes'
      && C.stoppedText('canceled') === 'Stopped' && C.stoppedText('too_many_open') === '' && C.stoppedText(undefined) === '');
    check('queueText: a stopped turn "Ended", one never run "Not run"',
      C.queueText([{ id: 'a', agent: 'x', status: 'failed', error: 'canceled' }, { id: 'b', agent: 'y', status: 'skipped', error: 'too_many_open' },
        { id: 'c', agent: 'z', status: 'failed', error: 'timeout' }])
      === 'Not run: @y (Too many mentions are open in this channel) \u00b7 Ended: @x (Stopped), @z (Stopped: it took longer than 10 minutes)');
    const chOwner = { role: 'owner', owner: 'me' };
    const chMember = { role: 'member', owner: 'ann' };
    check('canStop: an open mention, by its requester or the channel owner',
      C.canStop({ status: 'running', requested_by: 'me' }, 'me', chMember) && C.canStop({ status: 'queued', requested_by: 'ann' }, 'me', chOwner)
      && C.canStop({ status: 'awaiting_confirm', requested_by: 'me' }, 'me', chMember)
      && !C.canStop({ status: 'queued', requested_by: 'ann' }, 'me', chMember) && !C.canStop({ status: 'done', requested_by: 'me' }, 'me', chOwner)
      && !C.canStop({ status: 'failed', requested_by: 'me' }, 'me', chOwner) && !C.canStop({ status: 'running', requested_by: '' }, '', chOwner)
      && C.canStop({ status: 'queued', requested_by: 'ann' }, 'me', { owner: 'me' }));
    check('hasEarlier and firstPosition: a full page of 200 may have more before it',
      C.CHANNEL_PAGE === 200 && C.hasEarlier(Array.from({ length: 200 }, (_, i) => ({ position: i }))) && !C.hasEarlier(Array.from({ length: 199 }))
      && !C.hasEarlier([]) && !C.hasEarlier(null) && C.firstPosition([{ position: 7 }, { position: 3 }, {}]) === 3 && C.firstPosition([]) === 0);
    check('awaitingFor: only the requesting person\'s mentions',
      eq(C.awaitingFor([{ id: 1, status: 'awaiting_confirm', requested_by: 'me' }, { id: 2, status: 'awaiting_confirm', requested_by: 'ann' },
        { id: 3, status: 'queued', requested_by: 'me' }], 'me').map((m) => m.id), [1]) && C.awaitingFor([{ status: 'awaiting_confirm', requested_by: '' }], '').length === 0);
    check('parseChannelHash: #/ch/<id> and #/join/<token>; others null',
      eq(C.parseChannelHash('#/ch/c%2042'), { view: 'channel', id: 'c 42' }) && eq(C.parseChannelHash('#/join/tok_-1'), { view: 'join', token: 'tok_-1' })
      && eq(C.parseChannelHash('#join=AbC_-9'), { view: 'join', token: 'AbC_-9' })
      && C.parseChannelHash('#/c/1') === null && C.parseChannelHash('') === null && C.channelHash('a b') === '#/ch/a%20b');
    check('absoluteInviteUrl: the server\'s relative link made pasteable',
      C.absoluteInviteUrl('/#/join/tok', 'https://app.example.org') === 'https://app.example.org/#/join/tok'
      && C.absoluteInviteUrl('/#join=tok', 'https://app.example.org') === 'https://app.example.org/#join=tok'
      && C.absoluteInviteUrl('https://ar.example.org/#/join/t', 'https://other') === 'https://ar.example.org/#/join/t'
      // a link of an earlier version (the page was at /chat, which now redirects to /)
      && C.absoluteInviteUrl('https://ar.example.org/chat#/join/t', 'https://other') === 'https://ar.example.org/chat#/join/t'
      && C.absoluteInviteUrl('', 'https://x') === '');
    check('validateChannelName: 1..120 characters on one line',
      C.validateChannelName('Release war room') === '' && C.validateChannelName('  ') === C.TEXTS.name
      && C.validateChannelName('a\nb') === C.TEXTS.name && C.validateChannelName('x'.repeat(121)) === C.TEXTS.name);
    // the server counts UTF-16 units (HANA's NVARCHAR): 60 characters outside the BMP pass, 61 do not
    check('validateChannelName: counted in UTF-16 units, as the server does',
      C.validateChannelName('\u{1F600}'.repeat(60)) === '' && C.validateChannelName('\u{1F600}'.repeat(61)) === C.TEXTS.name
      && C.validateChannelName('x'.repeat(120)) === '' && C.validateChannelName('x'.repeat(119) + '\u{1F600}') === C.TEXTS.name);
    check('reconnectDelay: 1 s doubling to a 30 s ceiling',
      eq([0, 1, 2, 3, 4, 5, 6, 50].map((n) => C.reconnectDelay(n)), [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000])
      && C.reconnectDelay(-1) === 1000 && C.reconnectDelay(NaN) === 1000);
    check('membersLabel: one person, one agent', C.membersLabel(1, 1) === 'Members: 1 person, 1 agent'
      && C.membersLabel(3, 0) === 'Members: 3 people, 0 agents' && C.membersLabel(0, 2) === 'Members');
    check('mergeMessages: by id, ordered by position',
      eq(C.mergeMessages([{ id: 'b', position: 2, content: 'old' }], [{ id: 'a', position: 1 }, { id: 'b', position: 2, content: 'new' }]).map((m) => [m.id, m.content]),
        [['a', undefined], ['b', 'new']]));
    check('mergeMentions: fields merged, order kept', eq(C.mergeMentions([{ id: 1, agent: 'x', status: 'queued' }], [{ id: 1, status: 'running' }, { id: 2, agent: 'y' }]),
      [{ id: 1, agent: 'x', status: 'running' }, { id: 2, agent: 'y' }]));
    check('lastPosition, initials, unreadLabel', C.lastPosition([{ position: 3 }, { position: 7 }, {}]) === 7 && C.initials('Ann Peeters') === 'AP'
      && C.initials('wouter@example.org') === 'WO' && C.unreadLabel(3) === '3 unread' && C.unreadLabel(0) === '');
  }

  console.log('\n== channels: the API helpers ==');
  {
    const api = await import('../static/chat/api.js');
    const calls = [];
    globalThis.fetch = fakeFetch({ 'POST /channels/c1/messages': { status: 201, body: { message: { id: 'm1' }, mentions: [] } } }, calls, streamHub());
    await api.searchUsers('ann p');
    await api.createChannel('War room');
    await api.addChannelMember('c1', 'ann@example.org');
    await api.removeChannelMember('c1', 'a/b');
    await api.confirmMention('c1', 'm9', true);
    await api.markChannelRead('c1', 12);
    await api.listChannelMessages('c1', 4);
    await api.joinChannel('tok');
    await api.postChannelMessage('c1', { text: 'hi @btp-admin', files: [] });
    await api.listChannelMessages('c1');
    await api.listChannelMessagesBefore('c1', 251);
    await api.cancelMention('c1', 'n/1');
    await api.filePreviewFor({ id: 'f1', url: '/chat/api/channels/c1/files/f1' });
    await api.filePreviewFor({ id: 'f2', url: 'https://evil.example/x' });
    check('paths, methods and bodies of the contract', eq(calls.map((c) => `${c.method} ${c.path}`), [
      'GET /users?q=ann%20p', 'POST /channels', 'POST /channels/c1/members', 'DELETE /channels/c1/members/a%2Fb',
      'POST /channels/c1/mentions/m9/confirm', 'POST /channels/c1/read', 'GET /channels/c1/messages?after=4', 'POST /channels/join', 'POST /channels/c1/messages',
      'GET /channels/c1/messages', 'GET /channels/c1/messages?before=251', 'POST /channels/c1/mentions/n%2F1/cancel',
      'GET /channels/c1/files/f1/preview', 'GET /files/f2/preview',
    ]) && eq(calls[1].body, { name: 'War room' }) && eq(calls[2].body, { principal: 'ann@example.org' }) && eq(calls[4].body, { run: true })
      && eq(calls[5].body, { position: 12 }) && eq(calls[7].body, { token: 'tok' }) && calls[8].body.text === 'hi @btp-admin');
    check('every call carries X-Requested-With', calls.every((c) => c.headers['X-Requested-With'] === 'XMLHttpRequest'));
  }

  console.log('\n== channels: the sidebar section ==');
  {
    const { createSidebar } = await import('../static/chat/render/sidebar.js');
    const root = document.createElement('nav');
    document.body.appendChild(root);
    const hits = [];
    const sb = createSidebar(root, { onNewChannel: () => hits.push('new'), onSelect: (id) => hits.push(`sel:${id}`) });
    const base = { conversations: [], query: '', currentId: null, principal: 'p', view: 'chat' };
    sb.render({ ...base, channels: [{ id: 'c1', name: 'War room', unread: 2 }] });
    check('hidden unless /me says channels', !root.querySelector('.sb-channels'));
    sb.render({ ...base, channelsOn: true, channels: [] });
    check('an empty section says so, with a New channel button', root.querySelector('.sb-channels-empty')?.textContent === 'No channels yet.'
      && root.querySelector('button.sb-channel-new')?.getAttribute('aria-label') === 'New channel');
    root.querySelector('button.sb-channel-new').click();
    sb.render({ ...base, channelsOn: true, view: 'channel', currentChannelId: 'c2', channels: [
      { id: 'c1', name: '<b>War room</b>', unread: 3, status: 'running' }, { id: 'c2', name: 'Ops', unread: 5 }, { id: 'c3', name: 'Quiet', unread: 0 }] });
    const links = [...root.querySelectorAll('a.channel-link')];
    check('one link per channel to #/ch/<id>, the name as text', links.length === 3 && links[0].getAttribute('href') === '#/ch/c1'
      && links[0].querySelector('.conv-title').textContent === '<b>War room</b>' && !root.querySelector('.sb-channels b'));
    check('an unread badge with its label', links[0].querySelector('.channel-unread')?.textContent === '3' && links[0].getAttribute('aria-label') === '<b>War room</b>, 3 unread'
      && !links[2].querySelector('.channel-unread'));
    check('the open channel is current and shows no badge', links[1].getAttribute('aria-current') === 'page' && !links[1].querySelector('.channel-unread'));
    check('a running channel has a dot', !!links[0].parentElement.querySelector('.dot.running'));
    links[2].click();
    check('New channel and select call their handlers', eq(hits, ['new', 'sel:c3']));
    root.remove();
  }

  console.log('\n== channels: the @mention autocomplete ==');
  {
    const { createComposer } = await import('../static/chat/composer.js');
    const root = document.createElement('div');
    const zone = document.createElement('div');
    document.body.append(root, zone);
    const sent = [];
    const agents = [{ name: 'btp-admin', description: 'BTP' }, { name: 'entitlement-analyst' }, { name: 'sap-orders' }];
    const composer = createComposer(root, { getLimits: () => ({}), notify: () => {}, dropZone: zone, onSend: (t) => sent.push(t), onStop: () => {}, mentions: () => agents, placeholder: C.TEXTS.placeholder });
    const ta = root.querySelector('textarea');
    const list = root.querySelector('.mention-list');
    const type = (v) => { ta.value = v; ta.setSelectionRange(v.length, v.length); ta.dispatchEvent(new dom.window.Event('input', { bubbles: true })); };
    const key = (k, extra = {}) => { const e = new dom.window.KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true, ...extra }); ta.dispatchEvent(e); return e; };
    check('the composer is a combobox, list closed', ta.getAttribute('aria-autocomplete') === 'list' && list.hidden && ta.placeholder === C.TEXTS.placeholder);
    type('Can @e');
    check('@ opens the list of matching agents', !list.hidden && ta.getAttribute('aria-expanded') === 'true'
      && eq([...list.querySelectorAll('[role=option] .mention-name')].map((o) => o.textContent), ['@entitlement-analyst', '@sap-orders']));
    key('ArrowDown');
    check('ArrowDown moves the active option', list.querySelectorAll('[role=option]')[1].getAttribute('aria-selected') === 'true'
      && ta.getAttribute('aria-activedescendant') === list.querySelectorAll('[role=option]')[1].id);
    const enter = key('Enter');
    check('Enter picks (and does not send)', ta.value === 'Can @sap-orders ' && list.hidden && enter.defaultPrevented && sent.length === 0);
    type('@bt');
    key('Tab');
    check('Tab picks too', ta.value === '@btp-admin ');
    type('@b');
    key('Escape');
    check('Escape closes the list and keeps the text', list.hidden && ta.value === '@b');
    type('hello @nobody');
    check('no match, no list', list.hidden);
    key('Enter');
    check('Enter sends when the list is closed', sent.at(-1) === 'hello @nobody');
    type('@s');
    list.querySelector('[role=option]').dispatchEvent(new dom.window.MouseEvent('mousedown', { bubbles: true, cancelable: true }));
    check('a click picks', ta.value === '@sap-orders ');
    composer.setText('');
    root.remove(); zone.remove();
  }

  console.log('\n== channels: the channel view ==');
  {
    const { createChannelView } = await import('../static/chat/render/channelView.js');
    const ME = 'wouter@example.org';
    const detail = (over = {}) => ({
      id: 'c1', name: 'War room', owner: ME, role: 'owner', access: 'basic',
      members: [{ principal: ME, name: 'Wouter', role: 'owner' }, { principal: 'ann@example.org', name: 'Ann Peeters', role: 'member' }, { principal: 'bram@example.org', name: 'Bram', role: 'member' }],
      agents: [{ name: 'btp-admin', description: 'BTP', tier: 'basic', channel_safe: true, answering: true }, { name: 'sap-orders', description: 'Orders', tier: 'basic', channel_safe: false, answering: true }],
      invite: { active: false }, notice: 'Answers are visible to all members of this channel.', ...over,
    });
    const msgs = [
      { id: 'm1', position: 1, role: 'user', author_kind: 'person', author: 'ann@example.org', author_name: 'Ann <img src=x onerror=alert(1)>', content: 'Morning! @btp-admin can you check the quota?', parts: [], status: 'done', created_at: '2026-12-20T08:00:00Z' },
      { id: 'm2', position: 2, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', content: '## Quota\n\nAll **fine**. <img src=x onerror=alert(2)>',
        parts: [{ type: 'tool', id: 't1', name: 'list_entitlements', status: 'done', output: '12 services' }], status: 'done', created_at: '2026-12-20T08:01:00Z' },
    ];
    let mentions = [
      // an outcome from the channel's history: not in the strip (this view never saw it open)
      { id: 'n0', message_id: 'm1', agent: 'btp-admin', requested_by: ME, depth: 0, status: 'skipped', error: 'too_many_waiting' },
      { id: 'n1', message_id: 'm3', agent: 'btp-admin', requested_by: 'ann@example.org', requested_by_name: 'Ann', depth: 0, status: 'running' },
      { id: 'n2', message_id: 'm3', agent: 'sap-orders', requested_by: ME, requested_by_name: 'Wouter', depth: 0, status: 'awaiting_confirm' },
      { id: 'n3', message_id: 'm4', agent: 'sap-orders', requested_by: 'ann@example.org', requested_by_name: 'Ann', depth: 0, status: 'awaiting_confirm' },
    ];
    const calls = [];
    const hub = streamHub();
    const routes = {
      'GET /channels/c1': { body: detail() },
      'GET /channels/c1/messages': { body: msgs },
      'GET /channels/c1/mentions': () => ({ body: mentions }),
      'GET /channels/c1/messages?after=*': { body: [] },
      'POST /channels/c1/read': { body: { ok: true } },
    };
    globalThis.fetch = fakeFetch(routes, calls, hub);
    const notes = [];
    const changed = [];
    const goneIds = [];
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const view = createChannelView(mount, {
      notify: (t, k) => notes.push([t, k || 'info']), getMe: () => ({ principal: ME, developer: false }),
      onChannel: (d) => changed.push(d), onGone: (id) => goneIds.push(id), backoff: () => 30, readDelay: 10,
    });
    await view.open('c1');
    await tick(40);
    const $ = (s) => view.el.querySelector(s);
    const $$ = (s) => [...view.el.querySelectorAll(s)];
    check('open: the detail, the messages, the mentions, then the stream', ['GET /channels/c1', 'GET /channels/c1/messages', 'GET /channels/c1/mentions'].every((p) => calls.some((c) => `${c.method} ${c.path}` === p))
      && calls.some((c) => c.path === '/channels/c1/stream') && hub.opened() === 1);
    check('the visibility notice at the top (the server\'s text)', $('.ch-notice').getAttribute('role') === 'note' && $('.ch-notice').textContent === 'Answers are visible to all members of this channel.');
    const person = $$('article.ch-person')[0];
    check('a person\'s message: author name and the Person marker, text only',
      person.querySelector('.ch-author').textContent === 'Ann <img src=x onerror=alert(1)>' && person.querySelector('.ch-kind').textContent === 'Person'
      && !person.querySelector('img') && person.getAttribute('aria-label') === 'Ann <img src=x onerror=alert(1)> (person)');
    check('a mention of a channel agent is highlighted (as text)', person.querySelector('.ch-mention')?.textContent === '@btp-admin');
    const agent = $$('article.ch-agent')[0];
    check('an agent\'s answer: author, the Agent marker, markdown through DOMPurify, its tool activity',
      agent.querySelector('.from').textContent === 'btp-admin' && agent.querySelector('.ch-kind').textContent === 'Agent'
      && agent.querySelector('.body h2')?.textContent === 'Quota' && agent.querySelector('.body strong')?.textContent === 'fine'
      && !agent.querySelector('.body img[onerror]') && !!agent.querySelector('.activity-slot details.activity'));
    check('the queue strip', !$('.ch-queue').hidden && $('.ch-queue').textContent === 'Running: @btp-admin \u00b7 Waiting: @sap-orders (waiting for confirmation), @sap-orders (waiting for confirmation)');
    const cards = $$('.ch-confirm');
    check('the confirmation card only for the requesting person', cards.length === 1 && cards[0].dataset.id === 'n2'
      && cards[0].querySelector('.ch-confirm-text').textContent === '@sap-orders acts in SAP as you (it may read and change data); its answer is visible to all 3 members. Run?'
      && cards[0].querySelector('.ch-confirm-run').textContent === 'Run' && cards[0].querySelector('.ch-confirm-decline').textContent === 'Don\u2019t run');
    check('the members button counts the people', $('.ch-members-btn').textContent === 'Members \u00b7 3');
    check('read up to the newest message', calls.some((c) => c.method === 'POST' && c.path === '/channels/c1/read' && c.body.position === 2)
      && changed.some((d) => d.id === 'c1' && d.unread === 0));

    // confirm: 409 shows the server's text; run sends {run: true}
    routes['POST /channels/c1/mentions/n2/confirm'] = { status: 409, body: { detail: 'This mention is not waiting for a confirmation.' } };
    cards[0].querySelector('.ch-confirm-run').click();
    await tick();
    check('a refused confirmation shows the server\'s detail', notes.some(([t, k]) => t === 'This mention is not waiting for a confirmation.' && k === 'error'));
    routes['POST /channels/c1/mentions/n2/confirm'] = { body: { id: 'n2', agent: 'sap-orders', status: 'queued' } };
    $('.ch-confirm .ch-confirm-run').click();
    await tick();
    const conf = calls.filter((c) => c.path === '/channels/c1/mentions/n2/confirm');
    check('Run: POST .../confirm {run: true}; the card goes', eq(conf.at(-1).body, { run: true }) && !$$('.ch-confirm').length
      && $('.ch-queue').textContent.includes('@sap-orders, @sap-orders (waiting'));

    // live: a streamed answer to a mention, then the stored message replaces it
    hub.push('mention', { id: 'n1', agent: 'btp-admin', status: 'running' });
    hub.push('tool', { mention_id: 'n1', id: 'tA', name: 'list_subaccounts', status: 'running' });
    hub.push('text', { mention_id: 'n1', delta: 'Three subaccounts, ' });
    hub.push('text', { mention_id: 'n1', delta: 'all within quota.' });
    await tick(40);
    const live = $$('article.ch-agent').at(-1);
    check('a live answer streams in, with its author and activity', live.querySelector('.from').textContent === 'btp-admin'
      && live.querySelector('.body').textContent.includes('Three subaccounts, all within quota.') && live.querySelector('.ch-main').classList.contains('running')
      && !!live.querySelector('details.activity'));
    routes['GET /channels/c1/messages?after=*'] = { body: [{ id: 'm5', position: 5, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', content: 'Three subaccounts, all within quota.', parts: [], status: 'done', created_at: '2026-12-20T08:05:00Z' }] };
    hub.push('done', { mention_id: 'n1', message_id: 'm5', status: 'done' });
    hub.push('mention', { id: 'n1', agent: 'btp-admin', status: 'done' });
    await tick(60);
    check('done: the stored answer replaces the live one (no duplicate)', $$('article.ch-agent').length === 2
      && $$('article.ch-agent').at(-1).querySelector('.body').textContent.includes('all within quota') && !$$('article.ch-agent').at(-1).querySelector('.ch-main.running'));
    routes['GET /channels/c1/messages?after=*'] = { body: [] };
    // the other order: the stored message first, then usage and done of that turn
    hub.push('text', { mention_id: 'n9', delta: 'Short answer.' });
    await tick(20);
    hub.push('message', { id: 'm5b', position: 5.5, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n9', content: 'Short answer.', parts: [], status: 'done', created_at: '2026-12-20T08:05:30Z' });
    hub.push('usage', { mention_id: 'n9', input_tokens: 1, output_tokens: 1, total_tokens: 2 });
    hub.push('done', { mention_id: 'n9', message_id: 'm5b', status: 'done' });
    await tick(40);
    check('message before done: no empty live answer is left behind', $$('article.ch-agent').length === 3
      && $$('article.ch-agent').every((a) => a.querySelector('.body').textContent.trim() !== ''));
    // a hand-off message from another member arrives as a `message` event
    hub.push('message', { id: 'm6', position: 6, role: 'user', author_kind: 'person', author: 'bram@example.org', author_name: 'Bram', content: 'Thanks!', parts: [], status: 'done', created_at: '2026-12-20T08:06:00Z' });
    await tick(40);
    check('a message event adds the message', $$('article.ch-person').at(-1).querySelector('.ch-text').textContent === 'Thanks!');
    check('and it is marked read', calls.some((c) => c.path === '/channels/c1/read' && c.body.position === 6));

    // posting
    routes['POST /channels/c1/messages'] = { status: 201, body: { message: { id: 'm7', position: 7, role: 'user', author_kind: 'person', author: ME, author_name: 'Wouter', content: '@btp-admin and @sap-orders, again?', parts: [], status: 'done', created_at: '2026-12-20T08:07:00Z' },
      mentions: [{ id: 'n4', agent: 'btp-admin', status: 'queued' }, { id: 'n5', agent: 'sap-orders', status: 'awaiting_confirm' }] } };
    view.el.querySelector('textarea').value = '@btp-admin and @sap-orders, again?';
    view.el.querySelector('form.composer').requestSubmit();
    await tick(40);
    const post = calls.find((c) => c.method === 'POST' && c.path === '/channels/c1/messages');
    check('send: POST .../messages multipart with the text', post && post.body.text === '@btp-admin and @sap-orders, again?');
    check('send: my message is shown, the mentions join the queue, my new confirmation card appears',
      $$('article.ch-person.mine').length === 1 && $('.ch-queue').textContent.includes('@btp-admin') && $$('.ch-confirm').some((c) => c.dataset.id === 'n5'));
    routes['POST /channels/c1/messages'] = { status: 422, body: { detail: 'text is required' } };
    view.el.querySelector('textarea').value = 'x';
    view.el.querySelector('form.composer').requestSubmit();
    await tick(40);
    check('a refused message: the server\'s detail, the text back in the composer', notes.some(([t]) => t === 'text is required') && view.el.querySelector('textarea').value === 'x');
    view.el.querySelector('textarea').value = '';

    // a hand-off waiting for my confirmation: who handed it on, and the message the chain started from
    hub.push('mention', { id: 'n6', message_id: 'm5', agent: 'sap-orders', requested_by: ME, requested_by_name: 'Wouter', depth: 1, status: 'awaiting_confirm',
      parent_mention_id: 'n1', handed_off_by: 'btp-admin <b>x</b>', origin_message_id: 'm1' });
    await tick(20);
    const hand = $$('.ch-confirm').find((c) => c.dataset.id === 'n6');
    check('hand-off card: "@x handed this to @y" as text, then the question',
      hand && hand.querySelector('.ch-confirm-handoff-text').textContent === '@btp-admin <b>x</b> handed this to @sap-orders' && !hand.querySelector('b')
      && hand.querySelector('.ch-confirm-text').textContent.startsWith('@sap-orders acts in SAP as you'));
    check('hand-off card: labelled by the hand-off line and the question',
      hand.getAttribute('aria-labelledby').split(' ').length === 2
      && hand.getAttribute('aria-labelledby').split(' ').every((id) => !!view.el.querySelector(`#${id}`)));
    const originBtn = hand.querySelector('button.ch-confirm-origin');
    check('hand-off card: a button to the origin message', originBtn?.textContent === 'Show the message it started from' && originBtn.type === 'button');
    originBtn.click();
    const originNode = $$('article.ch-person')[0];
    check('the origin message is marked and focusable', originNode.classList.contains('ch-flash') && originNode.getAttribute('tabindex') === '-1');
    check('a person\'s own mention has no hand-off line', !$$('.ch-confirm').find((c) => c.dataset.id === 'n5')?.querySelector('.ch-confirm-handoff'));
    check('the queue strip names the hand-off', $('.ch-queue').textContent.includes('@sap-orders (handed off by @btp-admin <b>x</b>, waiting for confirmation)'));
    hub.push('mention', { id: 'n6', message_id: 'm5', agent: 'sap-orders', requested_by: ME, depth: 1, status: 'awaiting_confirm', handed_off_by: 'btp-admin', origin_message_id: 'gone' });
    await tick(20);
    $$('.ch-confirm').find((c) => c.dataset.id === 'n6').querySelector('button.ch-confirm-origin').click();
    check('an origin message that is not loaded: a fixed note', notes.some(([t]) => t === 'That message is not loaded here.'));
    // the two outcomes without a turn, worded in the strip
    hub.push('mention', { id: 'n6', agent: 'sap-orders', requested_by: ME, depth: 1, status: 'skipped', error: 'too_many_waiting', handed_off_by: 'btp-admin' });
    hub.push('mention', { id: 'n5', agent: 'sap-orders', requested_by: ME, depth: 0, status: 'failed', error: 'credential_required' });
    await tick(20);
    const strip = $('.ch-queue').textContent;
    check('outcomes: "Not run" with the fixed texts; their cards are gone',
      // in the order the mentions were made: n5 (my post) before n6 (the hand-off)
      strip.includes('Not run: @sap-orders (Sign in again: this request expired), @sap-orders (Too many mentions waiting for confirmation)')
      && !$$('.ch-confirm').some((c) => c.dataset.id === 'n5' || c.dataset.id === 'n6') && !$('.ch-queue').hidden);
    check('the old outcome of the history stays out of the strip', (strip.match(/Too many mentions/g) || []).length === 1);

    // files of a channel: the channel's own route (another member gets 404 on /chat/api/files/{id})
    hub.push('message', { id: 'm8', position: 8, role: 'user', author_kind: 'person', author: 'ann@example.org', author_name: 'Ann', content: 'The export', parts: [], status: 'done', created_at: '2026-12-20T08:08:00Z',
      files: [{ id: 'f1', name: 'quota.xlsx', media_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', size: 2048, kind: 'upload', url: '/chat/api/channels/c1/files/f1' }] });
    // a turn whose row the runner wrote at its start: the live copy takes that place
    hub.push('message', { id: 'm9', position: 9, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n7', content: '', parts: [], status: 'running', created_at: '2026-12-20T08:09:00Z' });
    hub.push('message', { id: 'm10', position: 10, role: 'user', author_kind: 'person', author: 'bram@example.org', author_name: 'Bram', content: 'While it runs', parts: [], status: 'done', created_at: '2026-12-20T08:09:10Z' });
    hub.push('note', { mention_id: 'n7', text: 'Sign in to the BTP connector' });
    hub.push('file', { mention_id: 'n7', file_id: 'f2', name: 'report.pdf', media_type: 'application/pdf', size: 900, url: '/chat/api/channels/c1/files/f2' });
    hub.push('text', { mention_id: 'n7', delta: 'Here is the report.' });
    await tick(40);
    const order = $$('article.ch-msg').slice(-3).map((a) => a.querySelector('.ch-author').textContent);
    check('a live answer streams in its row\'s place (before a later post)', eq(order, ['Ann', 'btp-admin', 'Bram'])
      && $$('article.ch-agent').at(-1).querySelector('.body').textContent.includes('Here is the report.') && !!$$('article.ch-agent').at(-1).querySelector('.ch-main.running'));
    const hrefs = $$('a.file-download').map((a) => a.getAttribute('href'));
    check('file cards in a channel use the channel\'s url (uploads and the live file event)',
      hrefs.includes('/chat/api/channels/c1/files/f1') && hrefs.includes('/chat/api/channels/c1/files/f2') && !hrefs.some((h) => h.startsWith('/chat/api/files/')));
    check('the turn\'s notice arrives as a note', $$('article.ch-agent').at(-1).textContent.includes('Sign in to the BTP connector'));
    hub.push('message', { id: 'm9', position: 9, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n7', content: 'Here is the report.', status: 'done', created_at: '2026-12-20T08:09:00Z',
      parts: [{ type: 'file', file_id: 'f2', name: 'report.pdf', media_type: 'application/pdf', size: 900, url: '/chat/api/channels/c1/files/f2' }] });
    hub.push('done', { mention_id: 'n7', message_id: 'm9', status: 'done' });
    await tick(60);
    const order2 = $$('article.ch-msg').slice(-3).map((a) => a.querySelector('.ch-author').textContent);
    check('done: the stored answer stays in its place, once, with the channel file url', eq(order2, ['Ann', 'btp-admin', 'Bram'])
      && $$('article.ch-agent').filter((a) => a.querySelector('.body').textContent.includes('Here is the report.')).length === 1
      && $$('a.file-download').some((a) => a.getAttribute('href') === '/chat/api/channels/c1/files/f2'));
    const api2 = await import('../static/chat/api.js');
    check('fileHref: only a channel file path is taken, else the chat route', api2.fileHref({ id: 'x', url: '/chat/api/channels/c1/files/x' }, true) === '/chat/api/channels/c1/files/x?inline=1'
      && api2.fileHref({ id: 'x', url: 'https://evil.example/x' }) === '/chat/api/files/x' && api2.fileHref({ id: 'y' }) === '/chat/api/files/y');

    // the stream ends: it reconnects and catches up
    const before = hub.opened();
    hub.end();
    await tick(120);
    check('the stream reconnects after it ends', hub.opened() > before);

    // a 404 on open: gone
    routes['GET /channels/c9'] = { status: 404, body: { detail: 'Not Found' } };
    await view.open('c9');
    await tick();
    check('open of an unknown channel: the fixed text, onGone', notes.some(([t]) => t === C.TEXTS.notFound) && eq(goneIds, ['c9']));
    view.close();
    check('close hides the view and stops the stream', view.el.hidden);

    // the members panel
    console.log('\n== channels: the members panel ==');
    globalThis.navigator.clipboard = { writeText: async (t) => { calls.push({ method: 'CLIP', path: t }); } };
    const catalogAsked = [];
    routes['GET /catalog'] = ({ path }) => { catalogAsked.push(path); return { body: { agents: [{ name: 'btp-admin' }, { name: 'sap-orders' }, { name: 'entitlement-analyst', tier: 'basic' }] } }; };
    routes['GET /catalog?access=advanced'] = ({ path }) => { catalogAsked.push(path); return { body: { agents: [] } }; };
    routes['GET /users?q=*'] = ({ path }) => ({ body: path.includes('ann') ? [{ principal: 'ann@example.org', name: 'Ann Peeters', email: 'ann@example.org' }, { principal: 'anna@example.org', name: 'Anna <b>V</b>', email: 'anna@example.org' }] : [] });
    await view.open('c1');
    await tick(40);
    view.el.querySelector('.ch-members-btn').click();
    await tick(40);
    const panel = view.members.el;
    const p$ = (s) => panel.querySelector(s);
    const p$$ = (s) => [...panel.querySelectorAll(s)];
    check('the panel opens with people, agents, the invite link and Delete (owner)', panel.open && p$$('.ch-person-item').length === 3 && p$$('.ch-agent-item').length === 2
      && !!p$('.ch-invite') && !!p$('.ch-delete') && !p$('.ch-leave'));
    check('the owner cannot be removed; others can', p$$('.ch-person-item')[0].querySelector('.ch-remove-person') === null && !!p$$('.ch-person-item')[1].querySelector('.ch-remove-person'));
    check('an agent safe for channels says so', p$$('.ch-agent-item')[0].textContent.includes(C.TEXTS.safe));
    const search = p$('.ch-search-input');
    calls.length = 0;
    search.value = 'an';
    search.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    await tick(320);
    check('search: fewer than 3 characters asks nothing', !calls.some((c) => c.path.startsWith('/users')) && p$('.ch-search-hint').textContent === C.TEXTS.searchMin);
    search.value = 'ann';
    search.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    await tick(320);
    check('search: 3 characters ask GET /users?q=, members left out, names as text', calls.some((c) => c.path === '/users?q=ann')
      && p$$('.ch-result').length === 1 && p$('.ch-result .ch-item-name').textContent === 'Anna <b>V</b>' && !p$('.ch-result b'));
    routes['POST /channels/c1/members'] = { status: 422, body: { detail: 'This channel has advanced agents: add only people with advanced access' } };
    p$('.ch-add-person').click();
    await tick();
    check('add person refused: the server\'s detail', notes.some(([t]) => t === 'This channel has advanced agents: add only people with advanced access'));
    routes['POST /channels/c1/members'] = { status: 200, body: detail({ members: [...detail().members, { principal: 'anna@example.org', name: 'Anna V', role: 'member' }] }) };
    p$('.ch-add-person').click();
    await tick();
    const addCall = calls.filter((c) => c.path === '/channels/c1/members').at(-1);
    check('add person: POST .../members {principal}, the list follows', eq(addCall.body, { principal: 'anna@example.org' }) && p$$('.ch-person-item').length === 4
      && view.el.querySelector('.ch-members-btn').textContent === 'Members \u00b7 4');
    routes['DELETE /channels/c1/members/ann%40example.org'] = { status: 204, body: null };
    routes['GET /channels/c1'] = { body: detail({ members: detail().members.filter((m) => m.principal !== 'ann@example.org') }) };
    p$$('.ch-person-item')[1].querySelector('.ch-remove-person').click();
    await tick();
    check('remove person: DELETE .../members/{principal}', calls.some((c) => c.method === 'DELETE' && c.path === '/channels/c1/members/ann%40example.org') && p$$('.ch-person-item').length === 2);
    const sel = p$('.ch-agent-select');
    check('a basic channel asks GET /catalog (not ?access=advanced)', eq(catalogAsked, ['/catalog']));
    check('add agent: the chat-usable agents not yet in the channel', eq([...sel.options].map((o) => o.value), ['', 'entitlement-analyst']));
    routes['POST /channels/c1/agents'] = { status: 422, body: { detail: 'An advanced agent needs every member to have advanced access' } };
    sel.value = 'entitlement-analyst';
    p$('form.ch-agent-add').requestSubmit();
    await tick();
    check('add agent refused: the server\'s detail', notes.some(([t]) => t === 'An advanced agent needs every member to have advanced access'));
    routes['POST /channels/c1/agents'] = { status: 200, body: detail({ agents: [...detail().agents, { name: 'entitlement-analyst', tier: 'basic', answering: true }] }) };
    p$('.ch-agent-select').value = 'entitlement-analyst';
    p$('form.ch-agent-add').requestSubmit();
    await tick();
    check('add agent: POST .../agents {name}', eq(calls.filter((c) => c.path === '/channels/c1/agents').at(-1).body, { name: 'entitlement-analyst' }) && p$$('.ch-agent-item').length === 3);
    routes['DELETE /channels/c1/agents/sap-orders'] = { status: 204, body: null };
    p$$('.ch-agent-item')[1].querySelector('.ch-remove-agent').click();
    await tick();
    check('remove agent: DELETE .../agents/{name}', calls.some((c) => c.method === 'DELETE' && c.path === '/channels/c1/agents/sap-orders'));
    // the invite link
    check('no link yet: the fixed text, Create invite link', p$('.ch-invite-state').textContent === C.TEXTS.inviteNone && p$('.ch-invite-reset').textContent === 'Create invite link');
    routes['POST /channels/c1/invite'] = { body: { url: '/#/join/tok123' } };
    p$('.ch-invite-reset').click();
    await tick();
    check('create: the link shown once with Copy, Reset and Revoke', p$('.ch-invite-url').value === `${dom.window.location.origin}/#/join/tok123`
      && p$('.ch-invite-reset').textContent === 'Reset link' && !!p$('.ch-invite-revoke'));
    p$('.ch-invite-copy').click();
    await tick();
    check('Copy puts the link on the clipboard', calls.some((c) => c.method === 'CLIP' && c.path === `${dom.window.location.origin}/#/join/tok123`) && notes.some(([t]) => t === C.TEXTS.copied));
    routes['DELETE /channels/c1/invite'] = { status: 204, body: null };
    p$('.ch-invite-revoke').click();
    await tick();
    check('revoke: DELETE .../invite, the link gone', calls.some((c) => c.method === 'DELETE' && c.path === '/channels/c1/invite') && !p$('.ch-invite-url')
      && p$('.ch-invite-state').textContent === C.TEXTS.inviteNone);
    // rename (owner)
    routes['PATCH /channels/c1'] = { body: detail({ name: 'War room 2' }) };
    p$('.ch-rename').value = 'War room 2';
    p$('.ch-name-section form').requestSubmit();
    await tick();
    check('rename: PATCH {name}', eq(calls.filter((c) => c.method === 'PATCH').at(-1).body, { name: 'War room 2' }));
    // delete asks first; 409 shows the detail
    p$('.ch-delete').click();
    const ask = [...document.querySelectorAll('dialog.channel-confirm')].at(-1);
    check('Delete asks first', ask.open && ask.textContent.includes(C.TEXTS.confirmDelete));
    routes['DELETE /channels/c1'] = { status: 409, body: { detail: 'an agent is answering' } };
    ask.querySelector('.btn.danger').click();
    await tick();
    check('delete refused (409): the server\'s detail', notes.some(([t]) => t === 'an agent is answering'));
    view.members.close();

    // a member: Leave, no owner tools
    routes['GET /channels/c1'] = { body: detail({ role: 'member', owner: 'ann@example.org' }) };
    view.close();
    await view.open('c1');
    await tick(40);
    view.el.querySelector('.ch-members-btn').click();
    await tick(20);
    check('a member: no search, no remove, no invite, Leave', !p$('.ch-search-input') && !p$('.ch-remove-person') && !p$('.ch-invite') && !!p$('.ch-leave') && !p$('.ch-agent-select'));
    routes['POST /channels/c1/leave'] = { status: 204, body: null };
    p$('.ch-leave').click();
    [...document.querySelectorAll('dialog.channel-confirm')].at(-1).querySelector('.btn.danger').click();
    await tick();
    check('leave: POST .../leave, then gone', calls.some((c) => c.method === 'POST' && c.path === '/channels/c1/leave') && goneIds.at(-1) === 'c1' && !panel.open);

    // join by invite link and create
    routes['POST /channels/join'] = ({ body }) => (body.token === 'good' ? { body: detail() } : { status: 404, body: { detail: 'No such channel' } });
    const joined = await view.join('good');
    const refused = await view.join('bad');
    check('join: POST /channels/join {token} answers the channel; a refusal shows the server\'s text', joined?.id === 'c1' && refused === null
      && notes.some(([t]) => t === 'No such channel'));
    let created = null;
    routes['POST /channels'] = { status: 201, body: detail({ id: 'c7', name: 'New one' }) };
    view.newChannel((c) => { created = c; });
    const cdlg = [...document.querySelectorAll('dialog.channel-create')].at(-1);
    cdlg.querySelector('form').requestSubmit();
    await tick();
    check('create: an empty name is refused before sending', cdlg.querySelector('.field-error').textContent === C.TEXTS.name && created === null);
    cdlg.querySelector('.ch-create-name').value = 'New one';
    cdlg.querySelector('form').requestSubmit();
    await tick();
    check('create: POST /channels {name}, the dialog closes, the channel handed on', created?.id === 'c7' && !cdlg.open
      && eq(calls.filter((c) => c.method === 'POST' && c.path === '/channels').at(-1).body, { name: 'New one' }));
    view.close();
    mount.remove();
  }

  await runPagingStopViewerIdle({ check, eq, dom });
  // the live stream across idle, reconnect and catch-up: its own file (this one stays under 1,000 lines)
  await (await import('./webchat_channels_live.mjs')).runChannelLiveSections({ check, eq, dom });
}

/** Paging (450 messages), Stop, the viewer on channel files and the idle rule. */
async function runPagingStopViewerIdle({ check, eq, dom }) {
  const { createChannelView } = await import('../static/chat/render/channelView.js');
  const ME = 'wouter@example.org';
  const detail = (over = {}) => ({
    id: 'c2', name: 'Shift log', owner: ME, role: 'owner', access: 'basic',
    members: [{ principal: ME, name: 'Wouter', role: 'owner' }, { principal: 'dirk@example.org', name: 'Dirk', role: 'member' }],
    agents: [{ name: 'btp-admin', tier: 'basic', answering: true }], invite: { active: false }, ...over,
  });
  const person = (i) => ({ id: `p${i}`, position: i, role: 'user', author_kind: 'person', author: 'dirk@example.org', author_name: 'Dirk',
    content: `Shift note ${i}`, parts: [], status: 'done', created_at: '2026-12-20T08:00:00Z' });

  console.log('\n== channels: paging (the newest 200 first, then the 200 before) ==');
  {
    const all = Array.from({ length: 450 }, (_, i) => person(i + 1));
    const calls = [];
    const hub = streamHub();
    const routes = {
      'GET /channels/c2': { body: detail() },
      'GET /channels/c2/mentions': { body: [] },
      // as the contract: without `after` the newest 200; `before=` the 200 before it; ascending
      'GET /channels/c2/messages*': ({ path }) => {
        const q = new URLSearchParams(path.split('?')[1] || '');
        if (q.has('after')) return { body: all.filter((m) => m.position > Number(q.get('after'))) };
        if (q.has('before')) return { body: all.filter((m) => m.position < Number(q.get('before'))).slice(-200) };
        return { body: all.slice(-200) };
      },
      'POST /channels/c2/read': { body: { ok: true } },
    };
    globalThis.fetch = fakeFetch(routes, calls, hub);
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const notes = [];
    const view = createChannelView(mount, { notify: (t, k) => notes.push([t, k || 'info']), getMe: () => ({ principal: ME }), backoff: () => 30, readDelay: 10 });
    const log = view.el.querySelector('.ch-log');
    // a laid-out log: 10 px per message, 100 px tall
    let top = 0;
    Object.defineProperty(log, 'scrollHeight', { configurable: true, get: () => log.querySelectorAll('article.ch-msg').length * 10 });
    Object.defineProperty(log, 'clientHeight', { configurable: true, get: () => 100 });
    Object.defineProperty(log, 'scrollTop', { configurable: true, get: () => top, set: (v) => { top = Math.max(0, v); } });
    await view.open('c2');
    await tick(40);
    const texts = () => [...view.el.querySelectorAll('article.ch-person .ch-text')].map((p) => p.textContent);
    const btn = view.el.querySelector('.ch-earlier-btn');
    check('open: the newest 200 of 450, in order, the thread at the bottom', texts().length === 200 && texts()[0] === 'Shift note 251' && texts().at(-1) === 'Shift note 450'
      && top === 2000 && calls.some((c) => c.method === 'GET' && c.path === '/channels/c2/messages'));
    check('read up to the newest position (450)', calls.some((c) => c.path === '/channels/c2/read' && c.body.position === 450));
    check('a full page: "Show earlier messages" above the oldest one, a button',
      !view.el.querySelector('.ch-earlier').hidden && btn.textContent === 'Show earlier messages' && btn.type === 'button'
      && view.el.querySelector('.ch-earlier').nextElementSibling === view.el.querySelector('.ch-messages'));
    top = 300; // the person reads somewhere in the middle
    btn.focus();
    btn.click();
    check('while loading: the button says so and is disabled', btn.disabled && btn.textContent === 'Loading earlier messages\u2026');
    await tick(40);
    check('the 200 before the oldest one (?before=251), prepended', calls.some((c) => c.path === '/channels/c2/messages?before=251')
      && texts().length === 400 && texts()[0] === 'Shift note 51' && texts().at(-1) === 'Shift note 450');
    check('the scroll position is kept (the same message stays in view)', top === 4000 - (2000 - 300));
    check('another full page: the button stays', !view.el.querySelector('.ch-earlier').hidden && !btn.disabled && btn.textContent === 'Show earlier messages');
    check('earlier messages do not move the read marker back', !calls.some((c) => c.path === '/channels/c2/read' && c.body.position < 450));
    // scrolling to the top loads the next page by itself
    top = 0;
    log.dispatchEvent(new dom.window.Event('scroll'));
    await tick(40);
    check('scrolled to the top: the 50 before (?before=51), all 450 shown', calls.some((c) => c.path === '/channels/c2/messages?before=51')
      && texts().length === 450 && texts()[0] === 'Shift note 1' && top === 4500 - 4000);
    check('a short page: no more earlier messages, the button goes', view.el.querySelector('.ch-earlier').hidden);
    const asked = calls.filter((c) => c.path.includes('before=')).length;
    log.dispatchEvent(new dom.window.Event('scroll'));
    await tick(20);
    check('nothing more is asked', calls.filter((c) => c.path.includes('before=')).length === asked);
    // a page that comes back empty stops it as well
    all.splice(0, 250); // 251..450 left: the first page is full, the one before it empty
    view.close();
    await view.open('c2');
    await tick(40);
    view.el.querySelector('.ch-earlier-btn').click();
    await tick(40);
    check('an empty page: the button goes, the thread unchanged', view.el.querySelector('.ch-earlier').hidden && texts().length === 200);
    routes['GET /channels/c2/messages*'] = ({ path }) => (path.includes('before=') ? { status: 500, body: { detail: 'boom' } } : { body: Array.from({ length: 200 }, (_, i) => person(i + 300)) });
    view.close();
    await view.open('c2');
    await tick(40);
    view.el.querySelector('.ch-earlier-btn').click();
    await tick(40);
    check('a failed page: the server\'s text, the button back', notes.some(([t, k]) => t === 'boom' && k === 'error') && !view.el.querySelector('.ch-earlier').hidden
      && !view.el.querySelector('.ch-earlier-btn').disabled);
    view.close();
    mount.remove();
  }

  console.log('\n== channels: Stop a mention ==');
  {
    const calls = [];
    const hub = streamHub();
    const mentions = [
      { id: 'n1', message_id: 'p1', agent: 'btp-admin', requested_by: ME, depth: 0, status: 'running' },
      { id: 'n2', message_id: 'p1', agent: 'sap-orders', requested_by: 'dirk@example.org', depth: 0, status: 'queued' },
      { id: 'n3', message_id: 'p1', agent: 'sap-orders', requested_by: ME, depth: 0, status: 'awaiting_confirm' },
    ];
    const rows = [person(1), { id: 'a2', position: 2, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n1',
      content: 'Checking the quota', parts: [], status: 'running', created_at: '2026-12-20T08:01:00Z' }];
    const routes = {
      'GET /channels/c2': { body: detail() },
      'GET /channels/c2/mentions': () => ({ body: mentions }),
      'GET /channels/c2/messages': { body: rows },
      'GET /channels/c2/messages?after=*': { body: [] },
      'POST /channels/c2/read': { body: { ok: true } },
      'POST /channels/c2/mentions/n2/cancel': { body: { id: 'n2', agent: 'sap-orders', requested_by: 'dirk@example.org', status: 'failed', error: 'canceled' } },
      'POST /channels/c2/mentions/n3/cancel': { status: 409, body: { detail: 'This mention has already ended.' } },
      'POST /channels/c2/mentions/n1/cancel': { body: { id: 'n1', agent: 'btp-admin', requested_by: ME, status: 'failed', error: 'canceled' } },
    };
    globalThis.fetch = fakeFetch(routes, calls, hub);
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const notes = [];
    const view = createChannelView(mount, { notify: (t, k) => notes.push([t, k || 'info']), getMe: () => ({ principal: ME }), backoff: () => 30, readDelay: 10 });
    await view.open('c2');
    await tick(40);
    const $ = (s) => view.el.querySelector(s);
    const $$ = (s) => [...view.el.querySelectorAll(s)];
    const group = $('.ch-stops');
    check('the owner: a Stop button per open mention, in a labelled group', !group.hidden && group.getAttribute('role') === 'group' && group.getAttribute('aria-label') === 'Stop a mention'
      && eq($$('.ch-stop-mention').map((b) => [b.dataset.id, b.textContent, b.getAttribute('aria-label'), b.type]), [
        ['n1', 'Stop @btp-admin', 'Stop @btp-admin (running)', 'button'], ['n2', 'Stop @sap-orders', 'Stop @sap-orders (queued)', 'button'],
        ['n3', 'Stop @sap-orders', 'Stop @sap-orders (waiting for confirmation)', 'button']]));
    const answer = $$('article.ch-agent')[0];
    const ansStop = answer.querySelector('button.ch-stop');
    check('the running answer has its own Stop', !ansStop.hidden && ansStop.textContent === 'Stop' && ansStop.getAttribute('aria-label') === 'Stop @btp-admin');
    $$('.ch-stop-mention').find((b) => b.dataset.id === 'n2').click();
    await tick(40);
    check('Stop: POST .../mentions/{mid}/cancel; the strip says it ended, its button goes',
      calls.some((c) => c.method === 'POST' && c.path === '/channels/c2/mentions/n2/cancel')
      && $('.ch-queue').textContent.includes('Ended: @sap-orders (Stopped)') && !$$('.ch-stop-mention').some((b) => b.dataset.id === 'n2'));
    $$('.ch-stop-mention').find((b) => b.dataset.id === 'n3').click();
    await tick(40);
    check('a 409 (already ended): the server\'s text', notes.some(([t, k]) => t === 'This mention has already ended.' && k === 'error'));
    ansStop.click();
    await tick(40);
    const ans = $$('article.ch-agent')[0];
    check('the running answer stopped: what it wrote stays, "Stopped", no failure, no Stop',
      ans.querySelector('.body').textContent.includes('Checking the quota') && ans.querySelector('.ch-outcome').textContent === 'Stopped'
      && !ans.querySelector('.ch-outcome').hidden && ans.querySelector('.ch-outcome').getAttribute('role') === 'status'
      && !ans.querySelector('.ch-main.running') && !ans.querySelector('.callout') && ans.querySelector('button.ch-stop').hidden);
    // the server's own outcomes: a timeout, too many open
    hub.push('message', { id: 'a3', position: 3, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n4', content: '', parts: [], status: 'running', created_at: '2026-12-20T08:02:00Z' });
    hub.push('mention', { id: 'n4', agent: 'btp-admin', requested_by: 'dirk@example.org', depth: 0, status: 'running' });
    hub.push('text', { mention_id: 'n4', delta: 'Half an answer' });
    hub.push('mention', { id: 'n5', agent: 'sap-orders', requested_by: ME, depth: 0, status: 'skipped', error: 'too_many_open' });
    await tick(40);
    hub.push('mention', { id: 'n4', agent: 'btp-admin', requested_by: 'dirk@example.org', depth: 0, status: 'failed', error: 'timeout' });
    hub.push('message', { id: 'a3', position: 3, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n4', content: 'Half an answer', parts: [], status: 'failed', error: 'timeout', created_at: '2026-12-20T08:02:00Z' });
    await tick(40);
    const timed = $$('article.ch-agent').at(-1);
    check('a turn over 10 minutes: "Stopped: it took longer than 10 minutes"', timed.querySelector('.ch-outcome').textContent === 'Stopped: it took longer than 10 minutes'
      && timed.querySelector('.body').textContent.includes('Half an answer') && !timed.querySelector('.callout'));
    check('too many open: the fixed text in the strip', $('.ch-queue').textContent.includes('Not run: @sap-orders (Too many mentions are open in this channel)'));
    view.close();
    // a member: only their own mentions
    routes['GET /channels/c2'] = { body: detail({ role: 'member', owner: 'dirk@example.org' }) };
    mentions.splice(0, mentions.length, { id: 'm1', agent: 'btp-admin', requested_by: 'dirk@example.org', status: 'queued' }, { id: 'm2', agent: 'btp-admin', requested_by: ME, status: 'queued' });
    await view.open('c2');
    await tick(40);
    check('a member: Stop only on their own mention', eq($$('.ch-stop-mention').map((b) => b.dataset.id), ['m2']));
    view.close();
    mount.remove();
  }

  console.log('\n== channels: the viewer opens channel files through the channel ==');
  {
    const calls = [];
    const hub = streamHub();
    const file = { id: 'f1', name: 'quota.csv', media_type: 'text/csv', size: 24, kind: 'upload', url: '/chat/api/channels/c2/files/f1' };
    const routes = {
      'GET /channels/c2': { body: detail() },
      'GET /channels/c2/mentions': { body: [] },
      'GET /channels/c2/messages': { body: [{ ...person(1), content: 'The export', files: [file] }] },
      'POST /channels/c2/read': { body: { ok: true } },
      'GET /channels/c2/files/f1/preview': { body: { kind: 'text', name: 'quota.csv', language: 'csv', text: 'a,b\n1,2', truncated: false } },
    };
    globalThis.fetch = fakeFetch(routes, calls, hub);
    const { createViewer } = await import('../static/chat/render/viewer.js');
    const viewer = createViewer();
    document.body.appendChild(viewer.el);
    const opened = [];
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const view = createChannelView(mount, {
      notify: () => {}, getMe: () => ({ principal: ME }), backoff: () => 30, readDelay: 10,
      onOpenFile: (f) => { opened.push(f); viewer.open({ key: `chfile:${f.id}`, type: 'file', id: String(f.id), name: f.name, media_type: f.media_type, size: f.size, url: f.url }, { focus: true }); },
    });
    await view.open('c2');
    await tick(40);
    const name = view.el.querySelector('.file-card .file-name');
    check('a channel file card opens in the viewer (keyboard too)', name.getAttribute('role') === 'button' && name.tabIndex === 0);
    name.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await tick(40);
    check('the card hands on the channel url', opened.length === 1 && opened[0].url === '/chat/api/channels/c2/files/f1');
    check('the preview through GET /channels/{cid}/files/{fid}/preview, not /files/{id}/preview',
      calls.some((c) => c.path === '/channels/c2/files/f1/preview') && !calls.some((c) => c.path === '/files/f1/preview'));
    check('the viewer shows it, Download on the channel route', viewer.isOpen() && !!viewer.el.querySelector('.viewer-body table')
      && viewer.el.querySelector('.viewer-download').getAttribute('href') === '/chat/api/channels/c2/files/f1');
    routes['GET /channels/c2/files/f9/preview'] = { status: 415, body: { detail: 'No preview for this file type' } };
    viewer.close();
    viewer.open({ key: 'chfile:f9', type: 'file', id: 'f9', name: 'x.bin', url: '/chat/api/channels/c2/files/f9' });
    await tick(40);
    check('no preview: the fixed text, Download on the channel route', viewer.el.querySelector('.viewer-error p')?.textContent === 'No preview for this file type'
      && viewer.el.querySelector('.viewer-error a').getAttribute('href') === '/chat/api/channels/c2/files/f9');
    viewer.close();
    viewer.el.remove();
    view.close();
    mount.remove();
  }

  console.log('\n== channels: the idle rule (poll and stream) ==');
  {
    const { createIdleWatch, createIdlePoll, IDLE_MS } = await import('../static/chat/idle.js');
    let clock = 1000;
    const watch = createIdleWatch({ idleMs: 50, now: () => clock });
    const log = [];
    watch.onIdle(() => log.push('idle'));
    watch.onWake(() => log.push('wake'));
    check('the rule is 10 minutes; active at first', IDLE_MS === 600000 && watch.active());
    clock += 60;
    await tick(80);
    check('no input for the idle time: idle, once', !watch.active() && eq(log, ['idle']));
    document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'a', bubbles: true }));
    check('key input: awake again', watch.active() && eq(log, ['idle', 'wake']));
    document.dispatchEvent(new dom.window.MouseEvent('pointermove', { bubbles: true }));
    check('more input while awake: no second wake', eq(log, ['idle', 'wake']));
    let vis = 'hidden';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => vis });
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    check('hidden: idle, not active', !watch.active() && log.at(-1) === 'idle');
    vis = 'visible';
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    check('visible again: a wake', watch.active() && log.at(-1) === 'wake');
    // the poll
    let polls = 0;
    const poll = createIdlePoll(() => { polls += 1; }, 15, watch);
    poll.start();
    await tick(50);
    check('the poll runs while active', polls >= 2 && poll.running());
    clock += 60;
    await tick(80);
    const stoppedAt = polls;
    await tick(50);
    check('idle: the poll stops, no timer left', polls === stoppedAt && !poll.running());
    document.dispatchEvent(new dom.window.MouseEvent('pointerdown', { bubbles: true }));
    check('the next input: one poll at once, the chain again', polls === stoppedAt + 1 && poll.running());
    clock += 60;
    await tick(80);
    vis = 'hidden';
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    const before = polls;
    vis = 'visible';
    document.dispatchEvent(new dom.window.Event('visibilitychange'));
    check('the tab becomes visible: one poll', polls === before + 1);
    poll.stop();
    watch.dispose();
    delete document.visibilityState;

    // the channel stream follows the same rule
    const fake = { on: true, idles: [], wakes: [], active() { return this.on; }, onIdle(fn) { this.idles.push(fn); }, onWake(fn) { this.wakes.push(fn); } };
    const calls = [];
    const hub = streamHub();
    globalThis.fetch = fakeFetch({
      'GET /channels/c2': { body: detail() }, 'GET /channels/c2/mentions': { body: [] },
      'GET /channels/c2/messages': { body: [person(1), person(2)] }, 'GET /channels/c2/messages?after=*': { body: [person(3)] },
      'POST /channels/c2/read': { body: { ok: true } },
    }, calls, hub);
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const view = createChannelView(mount, { notify: () => {}, getMe: () => ({ principal: ME }), idle: fake, backoff: () => 20, readDelay: 10 });
    await view.open('c2');
    await tick(40);
    check('open while active: one stream', hub.opened() === 1 && !hub.signals[0].aborted);
    fake.on = false;
    fake.idles.forEach((fn) => fn());
    await tick(60);
    check('idle: the stream is closed and not reopened', hub.signals[0].aborted && hub.opened() === 1);
    fake.wakes.forEach((fn) => fn());
    await tick(40);
    check('a wake that is not active (tab visible, no input): still closed', hub.opened() === 1);
    fake.on = true;
    calls.length = 0;
    fake.wakes.forEach((fn) => fn());
    await tick(60);
    check('the next input: a catch-up ?after=2, the mentions, then the stream again',
      calls.some((c) => c.path === '/channels/c2/messages?after=2') && calls.some((c) => c.path === '/channels/c2/mentions')
      && hub.opened() === 2 && !hub.signals[1].aborted
      && [...view.el.querySelectorAll('article.ch-person .ch-text')].map((p) => p.textContent).at(-1) === 'Shift note 3');
    view.close();
    check('close: the stream ends', hub.signals[1].aborted);
    fake.on = false;
    await view.open('c2');
    await tick(40);
    check('opened while idle: no stream until the next input', hub.opened() === 2);
    fake.on = true;
    fake.wakes.forEach((fn) => fn());
    await tick(60);
    check('then it connects', hub.opened() === 3);
    view.close();
    mount.remove();
  }
}
