// The channel view's live stream across the idle rule, reconnects and the
// catch-up read (static/chat/render/channelView.js). Run by
// tests/webchat_channels_ui.mjs (which owns the fake fetch and the stream hub).

import { fakeFetch, streamHub } from './webchat_channels_ui.mjs';

const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

export async function runChannelLiveSections({ check, eq, dom }) {
  const { createChannelView, CATCH_UP_PAGES } = await import('../static/chat/render/channelView.js');
  const ME = 'wouter@example.org';
  const detail = { id: 'c3', name: 'Live', owner: ME, role: 'owner', access: 'basic', members: [{ principal: ME, name: 'Wouter', role: 'owner' }],
    agents: [{ name: 'btp-admin', tier: 'basic', answering: true }], invite: { active: false } };
  const person = (i) => ({ id: `p${i}`, position: i, role: 'user', author_kind: 'person', author: 'dirk@example.org', author_name: 'Dirk',
    content: `Note ${i}`, parts: [], status: 'done', created_at: '2026-12-20T08:00:00Z' });
  const fakeIdle = () => ({ on: true, idles: [], wakes: [], active() { return this.on; }, onIdle(fn) { this.idles.push(fn); }, onWake(fn) { this.wakes.push(fn); },
    sleep() { this.on = false; this.idles.forEach((fn) => fn()); }, wake() { this.on = true; this.wakes.forEach((fn) => fn()); } });
  /** A view on channel c3 whose messages are `all` (paged as the server pages them: 200 a page). */
  function setup(all, extra = {}) {
    const calls = [];
    const hub = streamHub();
    const routes = {
      'GET /channels/c3': { body: detail },
      'GET /channels/c3/mentions': { body: [] },
      'GET /channels/c3/messages*': ({ path }) => {
        const q = new URLSearchParams(path.split('?')[1] || '');
        if (q.has('after')) return { body: all.filter((m) => m.position > Number(q.get('after'))).slice(0, 200) };
        if (q.has('before')) return { body: all.filter((m) => m.position < Number(q.get('before'))).slice(-200) };
        return { body: all.slice(-200) };
      },
      'POST /channels/c3/read': { body: { ok: true } },
      ...extra,
    };
    globalThis.fetch = fakeFetch(routes, calls, hub);
    const mount = document.createElement('main');
    document.body.appendChild(mount);
    const idle = fakeIdle();
    const view = createChannelView(mount, { notify: () => {}, getMe: () => ({ principal: ME }), idle, backoff: () => 20, readDelay: 10 });
    const texts = () => [...view.el.querySelectorAll('article.ch-person .ch-text')].map((p) => p.textContent);
    return { calls, hub, routes, view, idle, texts, done: () => { view.close(); mount.remove(); } };
  }
  const runningRow = { id: 'a2', position: 2, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n1',
    content: '', parts: [], status: 'running', created_at: '2026-12-20T08:01:00Z' };
  const count = (hay, needle) => hay.split(needle).length - 1;

  console.log('\n== channels: the live stream across idle and reconnect ==');
  {
    const t = setup([person(1), runningRow], { 'GET /channels/c3/mentions': { body: [{ id: 'n1', agent: 'btp-admin', requested_by: ME, status: 'running' }] } });
    await t.view.open('c3');
    await tick(40);
    t.hub.push('text', { mention_id: 'n1', delta: 'Three subaccounts, ' });
    t.hub.push('text', { mention_id: 'n1', delta: 'all fine.' });
    await tick(30);
    const body = () => t.view.el.querySelector('article.ch-agent .body').textContent;
    check('a live answer streams', count(body(), 'Three subaccounts, all fine.') === 1);
    t.idle.sleep();
    await tick(30);
    t.idle.wake();
    await tick(30);
    // the new subscription replays the running turn's events so far
    t.hub.push('text', { mention_id: 'n1', delta: 'Three subaccounts, ' });
    t.hub.push('text', { mention_id: 'n1', delta: 'all fine.' });
    await tick(40);
    check('back from idle while the agent answers: the replayed text is there once', count(body(), 'Three subaccounts, all fine.') === 1 && t.hub.opened() === 2);
    // a network reconnect replays too
    t.hub.end();
    await tick(80);
    t.hub.push('text', { mention_id: 'n1', delta: 'Three subaccounts, all fine.' });
    t.hub.push('text', { mention_id: 'n1', delta: ' More.' });
    await tick(40);
    check('after a reconnect: once, plus what came after', t.hub.opened() === 3 && count(body(), 'Three subaccounts, all fine.') === 1 && body().includes('fine. More.'));
    // hide / show / hide / show at once: one stream
    const from = t.hub.signals.length - 1; // the stream open now; the ended one before it does not count
    t.idle.sleep(); t.idle.wake(); t.idle.sleep(); t.idle.wake();
    await tick(60);
    const open = t.hub.signals.slice(from).filter((s) => !s.aborted).length;
    check('a fast hide / show / hide / show: one stream left open', open === 1);
    t.hub.push('message', { ...person(3), content: 'Once only' });
    await tick(30);
    check('and every event is applied once', t.texts().filter((x) => x === 'Once only').length === 1);
    // resume subscribes first, then reads what was missed
    t.idle.sleep();
    await tick(20);
    t.calls.length = 0;
    t.idle.wake();
    await tick(60);
    const iStream = t.calls.findIndex((c) => c.path === '/channels/c3/stream');
    const iAfter = t.calls.findIndex((c) => c.path.startsWith('/channels/c3/messages?after='));
    check('resume: the stream is opened before the catch-up ?after= (nothing stored in between is lost)', iStream >= 0 && iAfter > iStream);
    t.done();
  }

  console.log('\n== channels: the catch-up reads every missed page ==');
  {
    const all = [person(1), person(2)];
    const t = setup(all);
    await t.view.open('c3');
    await tick(40);
    t.idle.sleep();
    for (let i = 3; i <= 452; i++) all.push(person(i)); // 450 messages while the page was idle
    t.idle.wake();
    await tick(80);
    check('450 missed: three pages of ?after=, no hole', t.texts().length === 452 && t.texts().at(-1) === 'Note 452'
      && t.calls.filter((c) => c.path.startsWith('/channels/c3/messages?after=')).length >= 3
      && eq(t.texts().slice(0, 3), ['Note 1', 'Note 2', 'Note 3']));
    check('read up to the newest', t.calls.some((c) => c.path === '/channels/c3/read' && c.body.position === 452));
    t.idle.sleep();
    for (let i = 453; i <= 452 + 2500; i++) all.push(person(i)); // more than the catch-up reads
    t.calls.length = 0;
    t.idle.wake();
    await tick(150);
    const afters = t.calls.filter((c) => c.path.startsWith('/channels/c3/messages?after=')).length;
    check(`a gap longer than ${CATCH_UP_PAGES} pages: at most ${CATCH_UP_PAGES} pages, then the newest page afresh`,
      afters === CATCH_UP_PAGES && t.calls.some((c) => c.method === 'GET' && c.path === '/channels/c3/messages')
      && t.texts().length === 200 && t.texts()[0] === 'Note 2753' && t.texts().at(-1) === 'Note 2952'
      && !t.view.el.querySelector('.ch-earlier').hidden);
    check('the read marker is the newest shown', t.calls.some((c) => c.path === '/channels/c3/read' && c.body.position === 2952));
    t.done();
  }

  console.log('\n== channels: the members button and a join ==');
  {
    const t = setup([person(1)], { 'POST /channels/join': { body: detail } });
    await t.view.open('c3');
    await tick(40);
    const btn = t.view.el.querySelector('.ch-members-btn');
    check('the members button says "1 person, 1 agent"', btn.getAttribute('aria-label') === 'Members: 1 person, 1 agent');
    btn.click();
    await tick(20);
    const wasOpen = t.view.members.isOpen();
    const joined = await t.view.join('tok');
    check('a join link followed while the members panel is open closes the panel', wasOpen && joined?.id === 'c3' && !t.view.members.isOpen());
    t.done();
  }

  console.log('\n== channels: the reconnect back-off ==');
  {
    // the stream fails 4 times (a stopped server), then opens and ends at once, then opens with an event
    const seen = [];
    let fails = 4;
    const t = setup([person(1)]);
    const inner = globalThis.fetch;
    globalThis.fetch = (url, init) => {
      if (String(url).endsWith('/stream') && fails > 0) { fails -= 1; return Promise.reject(new TypeError('Failed to fetch')); }
      return inner(url, init);
    };
    const view2 = (await import('../static/chat/render/channelView.js')).createChannelView(document.createElement('main'), {
      notify: () => {}, getMe: () => ({ principal: ME }), readDelay: 10, backoff: (n) => { seen.push(n); return 5; },
    });
    t.done();
    await view2.open('c3');
    await tick(80);
    check('a stopped server: the wait grows with every failed attempt', eq(seen, [0, 1, 2, 3]));
    t.hub.end(); // opened, nothing received, ended at once
    await tick(40);
    check('a stream that opened and ended at once does not reset the back-off', seen.at(-1) === 4);
    t.hub.push('message', { ...person(2), content: 'Hello' });
    await tick(20);
    t.hub.end();
    await tick(40);
    check('a stream that delivered an event resets it', seen.at(-1) === 0);
    view2.close();
  }

  console.log('\n== channels: the stopped line, once per mention ==');
  {
    const answer = { ...runningRow, content: 'Half an answer', status: 'failed', error: 'canceled' };
    const note = { id: 'a3', position: 3, role: 'assistant', author_kind: 'agent', author: 'btp-admin', author_name: 'btp-admin', mention_id: 'n1',
      content: '', parts: [{ type: 'note', text: 'A file of this answer is no longer available.' }], status: 'done', created_at: '2026-12-20T08:02:00Z' };
    const t = setup([person(1), answer, note], { 'GET /channels/c3/mentions': { body: [{ id: 'n1', agent: 'btp-admin', requested_by: ME, status: 'failed', error: 'canceled' }] } });
    await t.view.open('c3');
    await tick(40);
    const shown = [...t.view.el.querySelectorAll('.ch-outcome')].filter((o) => !o.hidden);
    check('"Stopped" once, under the answer, not under its note row', shown.length === 1 && shown[0].textContent === 'Stopped'
      && shown[0].closest('article').querySelector('.body').textContent.includes('Half an answer'));
    t.done();
  }
}
