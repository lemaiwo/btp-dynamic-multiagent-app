// The members panel of a channel (a <dialog class="panel"> at the right
// edge): its people and agents. The owner renames the channel, adds people
// by searching the known users (3 characters at least), removes them, adds
// and removes the chat-usable admin agents, and creates, copies, resets or
// revokes the invite link; a member can leave. A refusal shows the server's
// `detail`. Everything of the server is inserted as text.

import * as api from '../api.js';
import { TEXTS, validateChannelName, absoluteInviteUrl } from '../channels.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}
function button(label, className, onClick) {
  const b = el('button', className, label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}

const SEARCH_DELAY = 250;

/**
 * createMembersPanel({notify, getMe, onChanged(channel), onGone(id, reason)})
 * -> {open(channel), update(channel), close(), isOpen(), el}
 * `onChanged` gets the channel detail after every change the server accepted;
 * `onGone` when the user left or deleted it.
 */
export function createMembersPanel({ notify, getMe, onChanged, onGone, searchDelay = SEARCH_DELAY }) {
  let channel = null;
  let inviteUrl = null; // shown once, right after a create or reset
  let searchSeq = 0;
  let searchTimer = null;
  let catalog = null;
  let catalogFor = null;

  const dlg = document.createElement('dialog');
  dlg.className = 'panel channel-members';
  dlg.setAttribute('aria-labelledby', 'channel-members-title');
  const frame = el('div', 'panel-frame');
  const head = el('div', 'panel-head');
  const title = el('h2', null, 'Channel members');
  title.id = 'channel-members-title';
  const closeBtn = button('\u00d7', 'icon-btn panel-close', () => close());
  closeBtn.setAttribute('aria-label', 'Close');
  head.append(title, closeBtn);
  const body = el('div', 'panel-body');
  const foot = el('div', 'panel-foot');
  frame.append(head, body, foot);
  dlg.appendChild(frame);
  document.body.appendChild(dlg);
  dlg.addEventListener('close', () => { clearTimeout(searchTimer); inviteUrl = null; });

  // a confirm for Leave and Delete
  const ask = document.createElement('dialog');
  ask.className = 'confirm channel-confirm';
  ask.setAttribute('aria-labelledby', 'channel-confirm-title');
  const askTitle = el('h3');
  askTitle.id = 'channel-confirm-title';
  const askText = el('p');
  const askRow = el('div', 'confirm-actions');
  let askThen = null;
  const askCancel = button('Cancel', 'btn', () => { askThen = null; ask.close(); });
  const askOk = button('OK', 'btn danger', () => { const fn = askThen; askThen = null; ask.close(); if (fn) fn(); });
  askRow.append(askCancel, askOk);
  ask.append(askTitle, askText, askRow);
  document.body.appendChild(ask);
  function confirmThen(heading, text, okLabel, fn) {
    askTitle.textContent = heading;
    askText.textContent = text;
    askOk.textContent = okLabel;
    askThen = fn;
    ask.showModal();
    askCancel.focus();
  }

  const me = () => getMe?.()?.principal || '';
  const isOwner = () => channel?.role === 'owner';
  const fail = (e, fallback) => { if (e?.status !== 401) notify(e?.detail || fallback, 'error'); };

  /** Apply a fresh channel detail (from the answer, else read again). */
  async function refreshFrom(answer) {
    let fresh = answer && typeof answer === 'object' && answer.id != null && Array.isArray(answer.members) ? answer : null;
    if (!fresh) {
      try { fresh = await api.getChannel(channel.id); } catch (e) { fail(e, TEXTS.loadFailed); return; }
    }
    channel = fresh;
    onChanged?.(fresh);
    render();
  }

  // ---- sections ----
  function nameSection() {
    const sec = el('section', 'panel-section ch-name-section');
    sec.appendChild(el('h3', null, 'Name'));
    if (!isOwner()) { sec.appendChild(el('p', 'ch-panel-name', String(channel.name ?? ''))); return sec; }
    const row = el('form', 'ch-row-form');
    const input = document.createElement('input');
    input.className = 'ch-rename';
    input.value = String(channel.name ?? '');
    input.setAttribute('aria-label', 'Channel name');
    const err = el('p', 'field-error');
    err.hidden = true;
    const save = el('button', 'btn small', 'Rename');
    save.type = 'submit';
    row.append(input, save);
    row.addEventListener('submit', async (e) => {
      e.preventDefault();
      const problem = validateChannelName(input.value);
      err.textContent = problem;
      err.hidden = !problem;
      if (problem || input.value.trim() === channel.name) return;
      save.disabled = true;
      try {
        await api.renameChannel(channel.id, input.value.trim());
        notify('Channel renamed.');
        await refreshFrom(null);
      } catch (ex) { fail(ex, 'The channel could not be renamed.'); save.disabled = false; }
    });
    sec.append(row, err);
    return sec;
  }

  function peopleSection() {
    const sec = el('section', 'panel-section ch-people');
    const members = Array.isArray(channel.members) ? channel.members : [];
    sec.appendChild(el('h3', null, `People (${members.length})`));
    const ul = el('ul', 'ch-list');
    for (const m of members) {
      const li = el('li', 'ch-item ch-person-item');
      const main = el('div', 'ch-item-main');
      const name = el('span', 'ch-item-name', String(m.name || m.principal || ''));
      main.appendChild(name);
      if (m.role === 'owner') name.appendChild(el('span', 'conv-tag', 'Owner'));
      if (m.principal === me()) name.appendChild(el('span', 'conv-tag', 'You'));
      if (m.name && m.principal && m.name !== m.principal) main.appendChild(el('span', 'ch-item-sub', String(m.principal)));
      li.appendChild(main);
      if (isOwner() && m.role !== 'owner') {
        const rm = button('Remove', 'btn small ghost danger-text ch-remove-person', () => removePerson(m));
        rm.setAttribute('aria-label', `Remove ${m.name || m.principal} from the channel`);
        li.appendChild(rm);
      }
      ul.appendChild(li);
    }
    sec.appendChild(ul);
    if (isOwner()) sec.appendChild(searchBox(members));
    return sec;
  }

  function searchBox(members) {
    const box = el('div', 'field ch-search');
    const label = el('label', 'field-label', 'Add people');
    const input = document.createElement('input');
    input.type = 'search';
    input.className = 'ch-search-input';
    input.id = 'ch-search-input';
    input.autocomplete = 'off';
    input.placeholder = 'Name or e-mail';
    label.htmlFor = input.id;
    const hint = el('p', 'field-hint ch-search-hint', TEXTS.searchMin);
    hint.id = 'ch-search-hint';
    input.setAttribute('aria-describedby', hint.id);
    const results = el('ul', 'ch-list ch-results');
    results.setAttribute('aria-label', 'People found');
    results.setAttribute('aria-live', 'polite');
    const taken = new Set(members.map((m) => m.principal));
    input.addEventListener('input', () => {
      clearTimeout(searchTimer);
      const q = input.value.trim();
      const mySeq = ++searchSeq;
      if (Array.from(q).length < 3) { results.replaceChildren(); hint.textContent = TEXTS.searchMin; return; }
      searchTimer = setTimeout(async () => {
        try {
          const found = await api.searchUsers(q);
          if (mySeq !== searchSeq) return;
          results.replaceChildren();
          const list = (Array.isArray(found) ? found : []).filter((u) => u && u.principal && !taken.has(u.principal)).slice(0, 10);
          hint.textContent = list.length ? '' : TEXTS.searchNone;
          for (const u of list) {
            const li = el('li', 'ch-item ch-result');
            const main = el('div', 'ch-item-main');
            main.appendChild(el('span', 'ch-item-name', String(u.name || u.principal)));
            const sub = [u.email, u.principal !== u.email ? u.principal : null].filter(Boolean).map(String).join(' \u00b7 ');
            if (sub) main.appendChild(el('span', 'ch-item-sub', sub));
            const add = button('Add', 'btn small ch-add-person', () => addPerson(u, add));
            add.setAttribute('aria-label', `Add ${u.name || u.principal}`);
            li.append(main, add);
            results.appendChild(li);
          }
        } catch (e) {
          if (mySeq !== searchSeq) return;
          if (e?.status !== 401) hint.textContent = e?.detail || TEXTS.searchFailed;
        }
      }, searchDelay);
    });
    box.append(label, input, hint, results);
    return box;
  }

  function agentsSection() {
    const sec = el('section', 'panel-section ch-agents');
    const agents = Array.isArray(channel.agents) ? channel.agents : [];
    sec.appendChild(el('h3', null, `Agents (${agents.length})`));
    sec.appendChild(el('p', 'field-hint', 'An agent answers when someone @mentions it, as the person who mentioned it.'));
    const ul = el('ul', 'ch-list');
    for (const a of agents) {
      const li = el('li', 'ch-item ch-agent-item');
      const main = el('div', 'ch-item-main');
      const name = el('span', 'ch-item-name', `@${String(a.name ?? '')}`);
      if (a.tier === 'advanced') name.appendChild(el('span', 'conv-tag', 'Advanced'));
      if (a.channel_safe === true) name.appendChild(el('span', 'conv-tag', TEXTS.safe));
      main.appendChild(name);
      if (a.description) main.appendChild(el('span', 'ch-item-sub', String(a.description)));
      if (a.answering === false) main.appendChild(el('span', 'ch-item-warn', TEXTS.notAnswering));
      li.appendChild(main);
      if (isOwner()) {
        const rm = button('Remove', 'btn small ghost danger-text ch-remove-agent', () => removeAgent(a));
        rm.setAttribute('aria-label', `Remove ${a.name} from the channel`);
        li.appendChild(rm);
      }
      ul.appendChild(li);
    }
    if (!agents.length) sec.appendChild(el('p', 'sb-empty', 'No agents yet.'));
    else sec.appendChild(ul);
    if (isOwner()) sec.appendChild(agentPicker(agents));
    return sec;
  }

  function agentPicker(agents) {
    const box = el('form', 'ch-row-form ch-agent-add');
    const sel = document.createElement('select');
    sel.className = 'ch-agent-select';
    sel.setAttribute('aria-label', 'Agent to add');
    const add = el('button', 'btn small', 'Add agent');
    add.type = 'submit';
    const taken = new Set(agents.map((a) => String(a.name)));
    const offered = (catalog?.agents || []).filter((a) => a && a.name && !taken.has(String(a.name)));
    const first = document.createElement('option');
    first.value = '';
    first.textContent = catalog ? (offered.length ? 'Pick an agent' : 'No other agent available') : 'Loading agents…';
    sel.appendChild(first);
    for (const a of offered) {
      const o = document.createElement('option');
      o.value = String(a.name);
      o.textContent = a.tier === 'advanced' ? `${a.name} (Advanced)` : String(a.name);
      sel.appendChild(o);
    }
    add.disabled = !offered.length;
    box.append(sel, add);
    box.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!sel.value) return;
      add.disabled = true;
      try {
        const answer = await api.addChannelAgent(channel.id, sel.value);
        notify(`@${sel.value} added.`);
        await refreshFrom(answer);
      } catch (ex) { fail(ex, 'The agent could not be added.'); add.disabled = false; }
    });
    return box;
  }

  function inviteSection() {
    const sec = el('section', 'panel-section ch-invite');
    sec.appendChild(el('h3', null, 'Invite link'));
    const active = channel.invite?.active === true || !!inviteUrl;
    if (inviteUrl) {
      sec.appendChild(el('p', 'field-hint', TEXTS.inviteOnce));
      const row = el('div', 'ch-row-form');
      const input = document.createElement('input');
      input.className = 'ch-invite-url';
      input.readOnly = true;
      input.value = inviteUrl;
      input.setAttribute('aria-label', 'Invite link');
      input.addEventListener('focus', () => input.select());
      const copy = button('Copy', 'btn small primary ch-invite-copy', () => copyLink(input));
      row.append(input, copy);
      sec.appendChild(row);
    } else {
      sec.appendChild(el('p', 'field-hint ch-invite-state', active ? TEXTS.inviteActive : TEXTS.inviteNone));
    }
    const actions = el('div', 'ch-actions');
    actions.appendChild(button(active ? 'Reset link' : 'Create invite link', 'btn small ch-invite-reset', () => resetLink()));
    if (active) actions.appendChild(button('Revoke link', 'btn small ghost danger-text ch-invite-revoke', () => revokeLink()));
    sec.appendChild(actions);
    return sec;
  }

  function render() {
    if (!channel) return;
    title.textContent = `Members of ${String(channel.name ?? 'the channel')}`;
    const keepFocus = document.activeElement && dlg.contains(document.activeElement) ? document.activeElement.className : null;
    const q = body.querySelector('.ch-search-input')?.value || '';
    body.replaceChildren(nameSection(), peopleSection(), agentsSection());
    if (isOwner()) body.appendChild(inviteSection());
    const input = body.querySelector('.ch-search-input');
    if (input && q) {
      // a re-render keeps the search: ask again (the list leaves out who just joined)
      input.value = q;
      const Ev = dlg.ownerDocument?.defaultView?.Event || Event;
      input.dispatchEvent(new Ev('input'));
    }
    if (keepFocus === 'ch-search-input' && input) input.focus();
    foot.replaceChildren();
    if (isOwner()) foot.appendChild(button('Delete channel', 'btn ghost danger-text ch-delete', () => askDelete()));
    else foot.appendChild(button('Leave channel', 'btn ghost danger-text ch-leave', () => askLeave()));
    foot.appendChild(button('Close', 'btn', () => close()));
  }

  // ---- actions ----
  async function addPerson(u, btn) {
    btn.disabled = true;
    try {
      const answer = await api.addChannelMember(channel.id, u.principal);
      notify(`${u.name || u.principal} added.`);
      await refreshFrom(answer);
    } catch (e) { fail(e, 'The person could not be added.'); btn.disabled = false; }
  }
  async function removePerson(m) {
    try {
      await api.removeChannelMember(channel.id, m.principal);
      notify(`${m.name || m.principal} removed.`);
      await refreshFrom(null);
    } catch (e) { fail(e, 'The person could not be removed.'); }
  }
  async function removeAgent(a) {
    try {
      await api.removeChannelAgent(channel.id, a.name);
      notify(`@${a.name} removed.`);
      await refreshFrom(null);
    } catch (e) { fail(e, 'The agent could not be removed.'); }
  }
  async function resetLink() {
    try {
      const answer = await api.resetInvite(channel.id);
      inviteUrl = typeof answer?.url === 'string' && answer.url ? absoluteInviteUrl(answer.url, document.defaultView?.location?.origin) : null;
      channel = { ...channel, invite: { active: true } };
      render();
      body.querySelector('.ch-invite-copy')?.focus();
    } catch (e) { fail(e, 'The invite link could not be made.'); }
  }
  async function revokeLink() {
    try {
      await api.revokeInvite(channel.id);
      inviteUrl = null;
      channel = { ...channel, invite: { active: false } };
      notify('Invite link revoked.');
      render();
    } catch (e) { fail(e, 'The invite link could not be revoked.'); }
  }
  async function copyLink(input) {
    try {
      await navigator.clipboard.writeText(input.value);
      notify(TEXTS.copied);
    } catch {
      input.focus();
      input.select();
      notify(TEXTS.copyFailed, 'error');
    }
  }
  function askLeave() {
    confirmThen('Leave this channel?', TEXTS.confirmLeave, 'Leave', async () => {
      try {
        await api.leaveChannel(channel.id);
        notify('You left the channel.');
        const id = channel.id;
        close();
        onGone?.(id, 'left');
      } catch (e) { fail(e, 'You could not leave the channel.'); }
    });
  }
  function askDelete() {
    confirmThen('Delete this channel?', TEXTS.confirmDelete, 'Delete', async () => {
      try {
        await api.deleteChannel(channel.id);
        notify('Channel deleted.');
        const id = channel.id;
        close();
        onGone?.(id, 'deleted');
      } catch (e) { fail(e, 'The channel could not be deleted.'); }
    });
  }

  async function loadCatalog() {
    const want = channel?.access === 'advanced' && getMe?.()?.developer === true ? 'advanced' : 'basic';
    if (catalog && catalogFor === want) return;
    try {
      const c = await api.getCatalog(want === 'advanced' ? 'advanced' : undefined);
      catalog = c && typeof c === 'object' ? c : { agents: [] };
      catalogFor = want;
    } catch { catalog = { agents: [] }; catalogFor = null; }
    if (dlg.open) render();
  }

  function close() { if (dlg.open) dlg.close(); if (ask.open) { askThen = null; ask.close(); } }

  return {
    el: dlg,
    open(ch) {
      channel = ch;
      inviteUrl = null;
      render();
      if (!dlg.open) dlg.showModal();
      if (isOwner()) loadCatalog();
      (body.querySelector('.ch-search-input') || closeBtn).focus();
    },
    /** A fresh detail from elsewhere (the channel view read it again). */
    update(ch) { if (!dlg.open || !ch || ch.id !== channel?.id) return; channel = ch; render(); },
    close,
    isOpen: () => dlg.open,
  };
}
