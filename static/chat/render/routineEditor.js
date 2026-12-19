// The editor of a routine: a <dialog> like the agent editor's. Name, agent
// (the orchestrator, my agents and the admin agents a BASIC conversation
// offers: a routine runs with basic access), prompt with a counter in code
// points, Daily / Weekly, the weekday (weekly only), the time of day in
// local time, and "Run on schedule". The fixed hint says what a routine can
// and cannot use. The form is checked by routines.js with fixed texts; the
// schedule is converted to UTC there. A server refusal (409, 422) shows the
// server's text in the editor's error line. Names of the catalogue go into
// <option> text only.

import * as api from '../api.js';
import { field } from './agentEditor.js';
import { LIMITS, TEXTS, WEEKDAYS, validateRoutine, routinePayload, toLocalSchedule, agentGroups, localOffset } from '../routines.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

let seq = 0;

/**
 * createRoutineEditor({notify, onSaved, offset, now}) -> {open(opts), close(), isOpen()}
 *   open({routine, catalog, mine, taken})  routine = the row to edit (null = new);
 *     mine = the user's own agents; taken = lower-cased names of the other routines.
 * `onSaved(row, {created})` after a 2xx.
 */
export function createRoutineEditor({ notify, onSaved, offset = localOffset, now = () => new Date() }) {
  const dialog = document.createElement('dialog');
  dialog.className = 'panel routine-editor';
  dialog.setAttribute('aria-labelledby', 'routine-editor-title');
  document.body.appendChild(dialog);
  let busy = false;
  dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener('close', () => { dialog.replaceChildren(); });

  function open({ routine = null, catalog = null, mine = [], taken = new Set() } = {}) {
    const editing = routine && routine.id ? routine : null;
    dialog.replaceChildren();
    const form = el('form', 'panel-form');
    form.noValidate = true;
    const head = el('header', 'panel-head');
    const h = el('h2', null, editing ? 'Edit routine' : 'New routine');
    h.id = 'routine-editor-title';
    const closeBtn = el('button', 'icon-btn panel-close', '×');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Close');
    closeBtn.addEventListener('click', () => { if (!busy) dialog.close(); });
    head.append(h, closeBtn);
    const body = el('div', 'panel-body');

    const hint = el('p', 'routine-hint', TEXTS.hint);

    const name = document.createElement('input');
    name.type = 'text';
    name.className = 'routine-name';
    name.maxLength = LIMITS.name;
    name.autocomplete = 'off';
    name.value = editing?.name || '';
    const fName = field('Name', name);
    fName.wrap.classList.add('routine-name-field');

    const agent = document.createElement('select');
    agent.className = 'routine-agent';
    for (const g of agentGroups(catalog, mine, editing?.agent_ref || null, editing?.agent_name || '')) {
      const og = document.createElement('optgroup');
      og.label = g.label;
      for (const o of g.options) {
        const opt = document.createElement('option');
        opt.value = o.value;
        opt.textContent = o.label;
        if (o.disabled) opt.disabled = true;
        og.appendChild(opt);
      }
      agent.appendChild(og);
    }
    agent.value = editing?.agent_ref || '';
    const fAgent = field('Agent', agent);

    const prompt = document.createElement('textarea');
    prompt.className = 'routine-prompt';
    prompt.rows = 6;
    // no maxLength: the browser counts UTF-16 units, the server code points
    prompt.placeholder = 'What the agent should do at every run, as you would ask it in the chat.';
    prompt.value = editing?.prompt || '';
    const count = el('p', 'counter');
    count.setAttribute('aria-live', 'polite');
    const updateCount = () => {
      const n = [...prompt.value].length;
      count.textContent = `${n.toLocaleString('en-US')} / ${LIMITS.prompt.toLocaleString('en-US')}`;
      count.classList.toggle('over', n > LIMITS.prompt);
    };
    prompt.addEventListener('input', updateCount);
    updateCount();
    const fPrompt = field('Prompt', prompt, { hint: count });
    fPrompt.wrap.classList.add('routine-prompt-field');

    // the schedule, in local time
    const local = editing ? toLocalSchedule(editing.schedule, offset, now()) : { kind: 'daily', weekday: 0, time: '07:00' };
    const kindSet = el('fieldset', 'routine-kind');
    kindSet.appendChild(el('legend', 'field-label', 'Repeats'));
    const group = `routine-kind-${++seq}`;
    const radios = {};
    for (const [value, label] of [['daily', 'Daily'], ['weekly', 'Weekly']]) {
      const lab = el('label', 'check inline');
      const r = document.createElement('input');
      r.type = 'radio';
      r.name = group;
      r.value = value;
      r.checked = (local.kind === 'weekly' ? 'weekly' : 'daily') === value;
      r.addEventListener('change', () => reflectKind());
      radios[value] = r;
      lab.append(r, el('span', null, label));
      kindSet.appendChild(lab);
    }
    const kindErr = el('p', 'field-error');
    kindErr.hidden = true;
    kindSet.appendChild(kindErr);
    const fKind = { control: radios.daily, setError(t) { kindErr.textContent = t || ''; kindErr.hidden = !t; } };

    const weekday = document.createElement('select');
    weekday.className = 'routine-weekday';
    WEEKDAYS.forEach((d, i) => {
      const o = document.createElement('option');
      o.value = String(i);
      o.textContent = d;
      weekday.appendChild(o);
    });
    weekday.value = String(Number.isInteger(local.weekday) ? local.weekday : 0);
    const fWeekday = field('Day of the week', weekday);
    fWeekday.wrap.classList.add('routine-weekday-field');

    const time = document.createElement('input');
    time.type = 'time';
    time.className = 'routine-time';
    time.step = 60;
    time.value = local.time || '07:00';
    const fTime = field('Time of day (your time)', time);

    const reflectKind = () => { fWeekday.wrap.hidden = !radios.weekly.checked; };
    reflectKind();

    const enabledRow = el('label', 'check routine-enabled-row');
    const enabled = document.createElement('input');
    enabled.type = 'checkbox';
    enabled.className = 'routine-enabled';
    enabled.checked = editing ? editing.enabled === true : true;
    enabledRow.append(enabled, el('span', 'check-text', 'Run on schedule'));

    const when = el('div', 'routine-when');
    when.append(fWeekday.wrap, fTime.wrap);
    const grid = el('div', 'panel-grid');
    grid.append(fName.wrap, fAgent.wrap, fPrompt.wrap);
    const sched = el('div', 'panel-section');
    sched.appendChild(el('h3', null, 'Schedule'));
    sched.append(kindSet, when, enabledRow);
    body.append(hint, grid, sched);

    const foot = el('footer', 'panel-foot');
    const formError = el('p', 'form-error');
    formError.setAttribute('role', 'alert');
    formError.hidden = true;
    const cancel = el('button', 'btn', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', () => { if (!busy) dialog.close(); });
    const save = el('button', 'btn primary', editing ? 'Save changes' : 'Create routine');
    save.type = 'submit';
    foot.append(formError, cancel, save);
    form.append(head, body, foot);
    dialog.appendChild(form);

    const fields = { name: fName, prompt: fPrompt, kind: fKind, weekday: fWeekday, time: fTime };
    const read = () => ({
      name: name.value,
      agent_ref: agent.value || null,
      prompt: prompt.value,
      kind: radios.weekly.checked ? 'weekly' : 'daily',
      weekday: radios.weekly.checked ? Number(weekday.value) : null,
      time: time.value,
      enabled: enabled.checked === true,
    });

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy) return;
      formError.hidden = true;
      const values = read();
      const errs = validateRoutine(values, { taken });
      let first = null;
      for (const [k, f] of Object.entries(fields)) { f.setError(errs[k] || ''); if (errs[k] && !first) first = f; }
      if (first) { first.control.focus(); return; }
      busy = true;
      save.disabled = true;
      try {
        const payload = routinePayload(values, offset, now());
        const row = editing ? await api.updateRoutine(editing.id, payload) : await api.createRoutine(payload);
        dialog.close();
        notify(editing ? 'Routine saved.' : 'Routine created.');
        onSaved?.(row, { created: !editing });
      } catch (err) {
        if (err?.status === 401) return;
        // 409 (the name, the limit) and 422 (the agent, a field): the server's own text
        formError.textContent = err?.detail || TEXTS.save_failed;
        formError.hidden = false;
      } finally {
        busy = false;
        save.disabled = false;
      }
    });

    dialog.showModal();
    name.focus();
  }

  return { open, close: () => dialog.open && dialog.close(), isOpen: () => dialog.open };
}
