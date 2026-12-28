// "Save as dashboard" (the viewer's button on a dashboard an answer of a chat
// conversation carries): a <dialog> with the title (the dashboard's), the
// agent that will refresh it (from GET /my/dashboards/agents; the
// conversation's agent when it is offered, else none: the user picks), the
// refresh request (the user message right before the answer, cut at 4,000
// code points), when it refreshes and, for "when I open it", after how many
// minutes. Checked by dashboards.js with the server's texts before anything
// is sent; a refusal of the server (404, 409, 413, 422) shows the server's
// own text in the dialog's error line, any other failure a fixed text. On 201
// the dialog closes and a toast says so, with an "Open" link to the new
// dashboard. Everything of the server and the model goes in as text or as a
// field's value.
//
// The form parts are shared with the edit dialog (render/dashboardEdit.js):
// dashboardFields(), fillAgents(), formValues(), showErrors().

import * as defaultApi from '../api.js';
import { field } from './agentEditor.js';
import { LIMITS, TEXTS, validateSaveForm, saveBody, refreshPromptFrom } from '../dashboards.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}
function button(label, className, type = 'button') {
  const b = el('button', className, label);
  b.type = type;
  return b;
}

// a refusal whose detail is the server's text for the user (the contract's refusals); anything else is a fixed text
const SERVER_TEXT = new Set([404, 409, 413, 422]);
export const refusalText = (err, fallback) => (SERVER_TEXT.has(err?.status) && typeof err.detail === 'string' && err.detail ? err.detail : fallback);

/**
 * The fields both dialogs share: {fields: {title, description?, agent, prompt,
 * mode, stale}, wraps: [field wrappers in order], agentNote, setMode()}.
 * `description: true` adds the description (the edit dialog only).
 */
export function dashboardFields({ description = false } = {}) {
  const make = (tag, className, type) => {
    const n = document.createElement(tag);
    n.className = className;
    if (type) n.type = type;
    return n;
  };
  const title = make('input', 'dash-f-title', 'text');
  title.autocomplete = 'off';
  const desc = description ? make('input', 'dash-f-desc', 'text') : null;
  if (desc) desc.autocomplete = 'off';
  const agent = make('select', 'dash-f-agent');
  const agentNote = el('p', 'field-hint dash-f-agent-note');
  agentNote.hidden = true;
  const prompt = make('textarea', 'dash-f-prompt');
  prompt.rows = 5;
  const mode = make('select', 'dash-f-mode');
  for (const [value, text] of [['manual', TEXTS.mode_manual], ['on_open', TEXTS.mode_on_open]]) {
    const o = el('option', null, text);
    o.value = value;
    mode.appendChild(o);
  }
  const stale = make('input', 'dash-f-stale', 'number');
  stale.min = String(LIMITS.staleMin);
  stale.max = String(LIMITS.staleMax);
  stale.step = '1';
  stale.inputMode = 'numeric';
  const f = {
    title: field(TEXTS.label_title, title),
    description: desc ? field(TEXTS.label_description, desc) : null,
    agent: field(TEXTS.label_agent, agent, { hint: agentNote }),
    prompt: field(TEXTS.label_prompt, prompt, { hint: el('p', 'field-hint', TEXTS.save_hint) }),
    mode: field(TEXTS.label_mode, mode),
    stale: field(TEXTS.label_stale, stale),
  };
  f.stale.wrap.classList.add('dash-f-stale-field');
  // a field's error goes once the user changes it (the next Save checks again)
  for (const x of Object.values(f)) if (x) for (const ev of ['input', 'change']) x.control.addEventListener(ev, () => x.setError(''));
  const setMode = () => { f.stale.wrap.hidden = mode.value !== 'on_open'; };
  mode.addEventListener('change', setMode);
  setMode();
  return { fields: f, wraps: Object.values(f).filter(Boolean).map((x) => x.wrap), agentNote, setMode };
}

/**
 * Fill the agent select: an empty "Choose an agent" option unless `current`
 * is offered, the agents grouped (admin, then mine), names as text. A
 * `current` agent that is not offered (the edit dialog) stays as an option,
 * marked as no longer available, so an edit of other fields keeps it.
 */
export function fillAgents(select, agents, { current = '', currentName = '', keepCurrent = false } = {}) {
  select.replaceChildren();
  const list = Array.isArray(agents) ? agents.filter((a) => a && typeof a.ref === 'string' && a.ref) : [];
  const offered = list.some((a) => a.ref === current);
  if (!offered && !(keepCurrent && current)) {
    const o = el('option', null, TEXTS.choose_agent);
    o.value = '';
    select.appendChild(o);
  }
  for (const [kind, label] of [['admin', TEXTS.admin_agents], ['mine', TEXTS.my_agents]]) {
    const of = list.filter((a) => (kind === 'mine' ? a.kind === 'mine' : a.kind !== 'mine'));
    if (!of.length) continue;
    const g = document.createElement('optgroup');
    g.label = label;
    for (const a of of) {
      const o = el('option', null, typeof a.name === 'string' && a.name ? a.name : a.ref);
      o.value = a.ref;
      g.appendChild(o);
    }
    select.appendChild(g);
  }
  if (!offered && keepCurrent && current) {
    const o = el('option', null, `${currentName || TEXTS.agent_gone} ${TEXTS.not_available}`);
    o.value = current;
    select.appendChild(o);
  }
  select.value = offered || keepCurrent ? current : '';
  return list.length;
}

/** The form's values as validateSaveForm reads them (the minutes only for on open). */
export function formValues(f) {
  const v = {
    title: f.title.control.value,
    agent_ref: f.agent.control.value,
    refresh_prompt: f.prompt.control.value,
    refresh_mode: f.mode.control.value,
  };
  if (f.description) v.description = f.description.control.value;
  if (v.refresh_mode === 'on_open') {
    const raw = f.stale.control.value.trim();
    v.stale_after_minutes = /^-?\d+$/.test(raw) ? Number(raw) : raw === '' ? null : Number(raw);
  }
  return v;
}

/** Show the client checks on the fields; focus the first refused one. Returns whether any. */
export function showErrors(f, errors) {
  const order = ['title', 'description', 'agent_ref', 'refresh_prompt', 'refresh_mode', 'stale_after_minutes'];
  const of = { title: f.title, description: f.description, agent_ref: f.agent, refresh_prompt: f.prompt, refresh_mode: f.mode, stale_after_minutes: f.stale };
  let first = null;
  for (const key of order) {
    if (!of[key]) continue;
    of[key].setError(errors[key] || '');
    if (errors[key] && !first) first = of[key].control;
  }
  if (first) first.focus();
  return !!first;
}

/** The dialog shell: {dialog, form, body, errorLine, showError, cancel, submit, foot}. */
export function dialogShell(className, heading, submitLabel) {
  const dialog = document.createElement('dialog');
  dialog.className = `panel ${className}`;
  const hid = `${className}-title-${Math.random().toString(36).slice(2, 8)}`;
  dialog.setAttribute('aria-labelledby', hid);
  const form = el('form', 'panel-form');
  form.noValidate = true;
  const head = el('header', 'panel-head');
  const h = el('h2', null, heading);
  h.id = hid;
  const close = button('×', 'icon-btn panel-close');
  close.setAttribute('aria-label', TEXTS.close);
  head.append(h, close);
  const body = el('div', 'panel-body');
  const foot = el('footer', 'panel-foot');
  const errorLine = el('p', 'form-error');
  errorLine.setAttribute('role', 'alert');
  errorLine.hidden = true;
  const cancel = button(TEXTS.cancel, `btn ${className}-cancel`);
  const submit = button(submitLabel, `btn primary ${className}-submit`, 'submit');
  foot.append(errorLine, cancel, submit);
  form.append(head, body, foot);
  dialog.appendChild(form);
  document.body.appendChild(dialog);
  const showError = (text) => { errorLine.textContent = text || ''; errorLine.hidden = !text; };
  return { dialog, form, body, errorLine, showError, cancel, close, submit };
}

/** A toast "Dashboard saved." with an Open link to it, in the page's toast box. */
export function savedToast(id) {
  let box = document.getElementById('toasts');
  if (!box) {
    box = el('div', 'toasts');
    box.id = 'toasts';
    box.setAttribute('aria-live', 'polite');
    document.body.appendChild(box);
  }
  const t = el('div', 'toast info dash-saved-toast', `${TEXTS.saved} `);
  const open = el('a', 'toast-open', TEXTS.open);
  open.href = `#/dashboards/${encodeURIComponent(String(id))}`;
  const gone = () => { t.classList.add('out'); setTimeout(() => t.remove(), 300); };
  open.addEventListener('click', () => gone());
  t.appendChild(open);
  box.appendChild(t);
  // longer than a plain toast (it has an action); kept while the pointer or the focus is on it
  let timer = null;
  const arm = () => { clearTimeout(timer); timer = setTimeout(gone, 8000); };
  t.addEventListener('mouseenter', () => clearTimeout(timer));
  t.addEventListener('focusin', () => clearTimeout(timer));
  t.addEventListener('mouseleave', arm);
  t.addEventListener('focusout', arm);
  arm();
  return t;
}

/**
 * Open the save dialog for `file` (a viewer item {id, name, title?}) of
 * `conversation` ({messages, agent_ref}). `title`: the dashboard's title.
 * Resolves when the agents are read (or failed).
 */
export async function openSaveDashboard({ api = defaultApi, file, conversation, title = '' } = {}) {
  const shell = dialogShell('dash-save', TEXTS.save_title, TEXTS.save);
  const { dialog, form, body, showError, cancel, close, submit } = shell;
  const ui = dashboardFields();
  const f = ui.fields;
  const grid = el('div', 'panel-grid');
  grid.append(...ui.wraps);
  body.appendChild(grid);
  let busy = false;
  const done = () => { if (!busy) dialog.close(); };
  cancel.addEventListener('click', done);
  close.addEventListener('click', done);
  dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener('close', () => dialog.remove());

  f.title.control.value = String(title || file?.title || '');
  f.prompt.control.value = refreshPromptFrom(conversation?.messages, file?.id);
  f.mode.control.value = 'manual';
  f.stale.control.value = '60';
  ui.setMode();
  f.agent.control.disabled = true;
  submit.disabled = true;
  fillAgents(f.agent.control, []);
  dialog.showModal();
  f.title.control.focus();

  try {
    const agents = await api.dashboardAgents();
    if (!dialog.open) return;
    const want = typeof conversation?.agent_ref === 'string' ? conversation.agent_ref : '';
    const n = fillAgents(f.agent.control, agents, { current: want });
    f.agent.control.disabled = false;
    if (n) submit.disabled = false;
    else { ui.agentNote.textContent = TEXTS.no_agents; ui.agentNote.hidden = false; }
  } catch {
    if (!dialog.open) return;
    ui.agentNote.textContent = TEXTS.agents_failed;
    ui.agentNote.hidden = false;
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (busy || submit.disabled) return;
    showError('');
    const values = formValues(f);
    if (showErrors(f, validateSaveForm(values))) return;
    busy = true;
    submit.disabled = true;
    try {
      const saved = await api.saveDashboardFromFile(saveBody(String(file.id), values));
      busy = false;
      dialog.close();
      if (saved && saved.id != null) savedToast(saved.id);
    } catch (err) {
      if (err?.status !== 401) showError(refusalText(err, TEXTS.save_failed));
    } finally {
      busy = false;
      if (dialog.open) submit.disabled = false;
    }
  });
}
