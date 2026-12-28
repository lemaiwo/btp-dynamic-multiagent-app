// The edit dialog of a saved dashboard (the page's ⋯ → Edit): title,
// description, the agent that refreshes it (GET /my/dashboards/agents; the
// current agent stays selectable when it is no longer offered, marked so),
// the refresh request, when it refreshes and after how many minutes, and the
// widgets: their order (Move up / Move down, buttons, the focus stays with the
// moved widget) and whether each is shown (Hide / Show, aria-pressed).
//
// Save checks the form with the server's texts (dashboards.js), then sends
// PATCH with `expected_updated_at` and only what changed (patchBody); nothing
// changed closes the dialog without a request. A 409 (changed meanwhile,
// also by a refresh) reads the dashboard again, fills the form from it (what
// was typed is replaced: the next Save starts from the version shown) and says
// so in a fixed text; when that read fails a fixed text says so and Save stays
// disabled. A 404, 413 or 422 shows the server's own text, on the field it
// names or in the error line. After any refusal the focus is on that field or
// the error line, inside the dialog. On 200 the dialog closes, a toast says so
// and the page gets the answer (`onSaved`). A hash route change closes the
// dialog (so does the page's hide(), through close()). The current agent is
// marked "(no longer available)" only once the agent list arrived and does not
// hold it. Everything of the server and the data is text.

import * as defaultApi from '../api.js';
import { TEXTS, validateSaveForm, patchBody } from '../dashboards.js';
import { dashboardFields, fillAgents, formValues, showErrors, dialogShell, refusalText, showRefusal, closeOnRoute } from './dashboardSave.js';

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

const widgetTitle = (w, i) => (typeof w?.title === 'string' && w.title ? w.title : `Widget ${i + 1}`);

/**
 * createDashboardEdit({api, notify}) -> {open(dashboard, {onSaved, returnFocus}), close(), isOpen()}
 * `open` resolves when the agents are read (or failed). `onSaved(fresh)`: the
 * dashboard the server answered (200) or read again after a 409.
 */
export function createDashboardEdit({ api = defaultApi, notify = () => {} } = {}) {
  let current = null; // {dialog}

  async function open(dashboard, { onSaved = () => {}, returnFocus = null } = {}) {
    if (current?.dialog.open) current.dialog.close();
    let base = dashboard;
    let widgets = [];
    let agents = null; // the list once read; null until then, or when it could not be read
    let busy = false;
    let stale = false; // a 409 whose read again failed: Save stays disabled

    const shell = dialogShell('dash-edit', TEXTS.edit_title, TEXTS.save);
    const { dialog, form, body, showError, cancel, close, submit } = shell;
    current = { dialog };
    const ui = dashboardFields({ description: true });
    const f = ui.fields;
    const grid = el('div', 'panel-grid');
    grid.append(...ui.wraps);
    const fs = el('fieldset', 'dash-edit-widgets-set');
    fs.appendChild(el('legend', null, TEXTS.label_widgets));
    fs.appendChild(el('p', 'field-hint', TEXTS.widgets_hint));
    const list = el('ol', 'dash-edit-widgets');
    fs.appendChild(list);
    body.append(grid, fs);

    const done = () => { if (!busy) dialog.close(); };
    cancel.addEventListener('click', done);
    close.addEventListener('click', done);
    dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
    dialog.addEventListener('close', () => {
      dialog.remove();
      if (returnFocus && typeof returnFocus.focus === 'function') returnFocus.focus();
    });
    closeOnRoute(dialog);

    // ---- the widget list ----
    function renderWidgets(focus = null) {
      list.replaceChildren();
      widgets.forEach((w, i) => {
        const li = el('li', 'dash-edit-widget');
        li.dataset.id = w.id;
        li.classList.toggle('is-hidden', w.hidden);
        const name = el('span', 'dash-w-title', w.title);
        const tag = el('span', 'dash-w-hidden', TEXTS.hidden_tag);
        tag.hidden = !w.hidden;
        const btns = el('span', 'dash-w-actions');
        const mk = (cls, label, aria, disabled, fn) => {
          const b = el('button', `btn small ${cls}`, label);
          b.type = 'button';
          b.setAttribute('aria-label', `${aria}: ${w.title}`);
          b.disabled = disabled;
          b.addEventListener('click', fn);
          return b;
        };
        const up = mk('dash-w-up', '↑', TEXTS.widget_up, i === 0, () => move(i, -1));
        up.title = TEXTS.widget_up;
        const down = mk('dash-w-down', '↓', TEXTS.widget_down, i === widgets.length - 1, () => move(i, 1));
        down.title = TEXTS.widget_down;
        const toggle = mk('dash-w-toggle', w.hidden ? TEXTS.widget_show : TEXTS.widget_hide, w.hidden ? TEXTS.widget_show : TEXTS.widget_hide, false, () => {
          widgets[i] = { ...w, hidden: !w.hidden };
          renderWidgets({ id: w.id, cls: 'dash-w-toggle' });
        });
        toggle.setAttribute('aria-pressed', String(w.hidden));
        btns.append(up, down, toggle);
        li.append(name, tag, btns);
        list.appendChild(li);
      });
      if (focus) {
        const li = [...list.children].find((n) => n.dataset.id === focus.id);
        let b = li?.querySelector(`.${focus.cls}`);
        if (b?.disabled) b = li.querySelector(focus.cls === 'dash-w-up' ? '.dash-w-down' : '.dash-w-up');
        b?.focus();
      }
    }
    function move(i, by) {
      const j = i + by;
      if (j < 0 || j >= widgets.length) return;
      const w = widgets[i];
      widgets.splice(i, 1);
      widgets.splice(j, 0, w);
      renderWidgets({ id: w.id, cls: by < 0 ? 'dash-w-up' : 'dash-w-down' });
    }

    // ---- fill from a dashboard ----
    function fill(d) {
      base = d;
      f.title.control.value = typeof d.title === 'string' ? d.title : '';
      f.description.control.value = typeof d.description === 'string' ? d.description : '';
      f.prompt.control.value = typeof d.refresh_prompt === 'string' ? d.refresh_prompt : '';
      f.mode.control.value = d.refresh_mode === 'on_open' ? 'on_open' : 'manual';
      f.stale.control.value = Number.isInteger(d.stale_after_minutes) ? String(d.stale_after_minutes) : '60';
      ui.setMode();
      const ref = typeof d.agent?.ref === 'string' ? d.agent.ref : '';
      fillAgents(f.agent.control, agents || [], { current: ref, currentName: typeof d.agent?.name === 'string' ? d.agent.name : '', keepCurrent: true, listKnown: agents !== null });
      const ws = Array.isArray(d.layout?.widgets) ? d.layout.widgets : [];
      widgets = ws.filter((w) => w && typeof w.id === 'string').map((w, i) => ({ id: w.id, title: widgetTitle(w, i), hidden: w.hidden === true }));
      renderWidgets();
      for (const x of Object.values(f)) x?.setError('');
    }

    fill(base);
    submit.disabled = true;
    dialog.showModal();
    f.title.control.focus();
    try {
      const got = await api.dashboardAgents();
      agents = Array.isArray(got) ? got : [];
    } catch {
      agents = null;
      ui.agentNote.textContent = TEXTS.agents_failed;
      ui.agentNote.hidden = false;
    }
    if (!dialog.open) return;
    const chosen = f.agent.control.value;
    fillAgents(f.agent.control, agents || [], { current: chosen, currentName: typeof base.agent?.name === 'string' ? base.agent.name : '', keepCurrent: true, listKnown: agents !== null });
    submit.disabled = false;

    /** After a 409: the version of the server in the form, and a fixed text that says so (or that it could not be read). */
    async function reloadAfterConflict() {
      let fresh = null;
      try { fresh = await api.getDashboard(String(base.id)); } catch { fresh = null; }
      if (!dialog.open) return;
      if (!fresh || typeof fresh !== 'object') {
        stale = true;
        submit.disabled = true;
        showRefusal(f, shell, TEXTS.reload_failed);
        return;
      }
      fill(fresh);
      onSaved(fresh);
      showRefusal(f, shell, TEXTS.changed_elsewhere);
    }

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || stale || submit.disabled) return;
      showError('');
      const values = formValues(f);
      if (showErrors(f, validateSaveForm(values))) return;
      const edits = { ...values, widgets: widgets.map((w) => ({ id: w.id, hidden: w.hidden })) };
      if (values.refresh_mode !== 'on_open') delete edits.stale_after_minutes;
      let patch;
      try { patch = patchBody(base, edits); } catch { showError(TEXTS.save_failed); return; }
      if (Object.keys(patch).length === 1) { dialog.close(); return; } // nothing changed
      busy = true;
      submit.disabled = true;
      try {
        const fresh = await api.patchDashboard(String(base.id), patch);
        busy = false;
        dialog.close();
        notify(TEXTS.changes_saved);
        if (fresh && typeof fresh === 'object') onSaved(fresh);
      } catch (err) {
        busy = false;
        if (err?.status === 401) return;
        if (err?.status === 409) await reloadAfterConflict();
        else showRefusal(f, shell, refusalText(err, TEXTS.save_failed));
      } finally {
        busy = false;
        if (dialog.open) submit.disabled = stale;
      }
    });
  }

  return {
    open,
    close: () => { if (current?.dialog.open) current.dialog.close(); },
    isOpen: () => !!current?.dialog.open,
  };
}
