// @mention autocomplete on a textarea (the channel composer): typing '@'
// opens a listbox of the channel's agents that match what follows it; Arrow
// keys move, Enter or Tab picks, Escape closes, a click picks. The textarea
// is the combobox (aria-autocomplete, aria-controls, aria-expanded,
// aria-activedescendant). A key the picker uses is preventDefault()-ed, so
// the composer's own Enter handler, registered after this one, leaves it.

import { mentionQuery, matchAgents, applyMention } from './channels.js';

let seq = 0;

export function attachMentionPicker(textarea, { getAgents }) {
  const id = `mention-list-${++seq}`;
  const list = document.createElement('ul');
  list.className = 'mention-list';
  list.id = id;
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', 'Agents in this channel');
  list.hidden = true;
  textarea.setAttribute('aria-autocomplete', 'list');
  textarea.setAttribute('aria-controls', id);
  textarea.setAttribute('aria-expanded', 'false');

  let items = [];
  let active = 0;
  let range = null; // {start, caret}

  function close() {
    if (list.hidden) return;
    list.hidden = true;
    items = [];
    range = null;
    textarea.setAttribute('aria-expanded', 'false');
    textarea.removeAttribute('aria-activedescendant');
  }

  function render() {
    list.replaceChildren();
    items.forEach((a, i) => {
      const li = document.createElement('li');
      li.id = `${id}-${i}`;
      li.className = `mention-option${i === active ? ' active' : ''}`;
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', String(i === active));
      const name = document.createElement('span');
      name.className = 'mention-name';
      name.textContent = `@${a.name}`;
      li.appendChild(name);
      if (a.description) {
        const d = document.createElement('span');
        d.className = 'mention-desc';
        d.textContent = String(a.description);
        li.appendChild(d);
      }
      // mousedown, not click: the textarea keeps the focus and the caret
      li.addEventListener('mousedown', (e) => { e.preventDefault(); pick(i); });
      list.appendChild(li);
    });
    textarea.setAttribute('aria-activedescendant', `${id}-${active}`);
  }

  function update() {
    const caret = textarea.selectionStart ?? textarea.value.length;
    const q = mentionQuery(textarea.value, caret);
    const agents = q ? matchAgents(getAgents() || [], q.query) : [];
    if (!q || !agents.length) { close(); return; }
    const same = range && range.start === q.start && items.length === agents.length && items.every((a, i) => a.name === agents[i].name);
    items = agents;
    range = { start: q.start, caret };
    if (!same) active = 0;
    active = Math.min(active, items.length - 1);
    list.hidden = false;
    textarea.setAttribute('aria-expanded', 'true');
    render();
  }

  function pick(i) {
    const a = items[i];
    if (!a || !range) { close(); return; }
    const { text, caret } = applyMention(textarea.value, range.start, range.caret, a.name);
    close();
    textarea.value = text;
    textarea.setSelectionRange(caret, caret);
    // the composer grows and enables Send; the caret now follows a space, so the list stays closed
    const Ev = textarea.ownerDocument?.defaultView?.Event || Event;
    textarea.dispatchEvent(new Ev('input', { bubbles: true }));
    textarea.focus();
  }

  textarea.addEventListener('keydown', (e) => {
    if (list.hidden || e.isComposing) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      active = (active + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
      render();
    } else if ((e.key === 'Enter' && !e.shiftKey) || (e.key === 'Tab' && !e.shiftKey)) {
      e.preventDefault();
      pick(active);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close();
    }
  });
  textarea.addEventListener('input', update);
  textarea.addEventListener('keyup', (e) => { if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) update(); });
  textarea.addEventListener('click', update);
  textarea.addEventListener('blur', () => close());

  return {
    el: list,
    close,
    isOpen: () => !list.hidden,
    /** The agent names offered right now (tests). */
    options: () => items.map((a) => a.name),
  };
}
