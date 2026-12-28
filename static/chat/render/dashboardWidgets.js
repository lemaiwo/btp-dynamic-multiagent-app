// The widgets of a saved dashboard (layout version 2): kpi, table, the five
// charts, list, agenda, text, and a notice for a widget this version cannot
// show. A widget's paths are resolved against the snapshot's data
// (static/chat/paths.js: own keys only, never the prototype) and the values
// formatted by static/chat/dashboards.js. KPI tiles, tables and charts are
// drawn by render/charts.js, unchanged.
//
// The layout and the data were written by a model. Every text from either
// reaches the page through textContent; no element, attribute name, class
// name, id or URL is made from them. A widget's type picks a class from a
// fixed table, a tag colour one of the six `dash-tag-*` classes (an unknown
// tag or colour gets none). A missing path renders empty (an en dash, or
// "No items" for a list), never a throw.
//
// Public API
//   renderWidget(widget, data, { theme, width, locale, timeZone }) -> <section
//       class="dash-card …">; el.setTheme(theme) re-renders charts and KPI tiles
//   renderWidgets(layout, data, opts) -> <div class="dash-grid">: the widgets
//       that are not hidden, in layout order; el.setTheme(theme); el._cards =
//       [{id, el}] (the widget ids for the page, kept out of the DOM)
//   TAG_CLASSES, WIDGET_TEXTS

import { chartView, kpiTile, dataTable } from './charts.js';
import { resolve } from '../paths.js';
import { formatValue, groupAgendaByDay, dayKey, kpiNumber, TEXTS, EMPTY } from '../dashboards.js';

/** The six tag colours of the contract and the one class each maps to. */
export const TAG_CLASSES = Object.freeze({
  green: 'dash-tag-green', red: 'dash-tag-red', orange: 'dash-tag-orange',
  blue: 'dash-tag-blue', yellow: 'dash-tag-yellow', grey: 'dash-tag-grey',
});

/** Fixed texts of the widgets; nothing of the data or the layout is in them. */
export const WIDGET_TEXTS = Object.freeze({
  no_items: TEXTS.empty_widget,
  unsupported: TEXTS.unsupported,
  no_date: TEXTS.no_date,
  all_day: 'All day',
  details: 'Details',
  all_hidden: 'No widget to show.',
  chart_failed: 'This chart could not be drawn.',
  table: 'Table',
  chart: 'Chart',
});
/** The toggle's accessible name, as the viewer words it (render/dashboard.js). */
const toggleLabel = (title, showingTable) => (showingTable ? `Show ${title} as a chart` : `Show ${title} as a table`);

// the class of a widget type comes from this table only, never from the type's text
const TYPE_CLASS = Object.freeze({
  kpi: 'dash-kpi', table: 'dash-table', bar: 'dash-bar', line: 'dash-line', area: 'dash-area',
  pie: 'dash-pie', scatter: 'dash-scatter', list: 'dash-list-widget', agenda: 'dash-agenda-widget',
  text: 'dash-text-widget', unsupported: 'dash-unsupported-widget',
});
const CHARTS = new Set(['bar', 'line', 'area', 'pie', 'scatter']);
const STACKABLE = new Set(['bar', 'area']);
const FORMATS = new Set(['number', 'percent', 'currency', 'hours', 'date', 'datetime', 'time', 'text']);
const CHART_FORMATS = new Set(['number', 'percent', 'currency']);
const NUMERIC_FORMATS = new Set(['number', 'percent', 'currency', 'hours']);
const FALLBACK_WIDTH = 480;

const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const str = (v) => (typeof v === 'string' ? v : '');
const typeOf = (w) => (isObj(w) && typeof w.type === 'string' && own(TYPE_CLASS, w.type) ? w.type : 'unsupported');

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = String(text);
  return n;
}

/** The value a binding names in `from`, or null. */
const valueAt = (from, path) => resolve(from, path)[1];

/** The list a binding names, or null when there is none. */
function listAt(data, path) {
  const v = valueAt(data, path);
  return Array.isArray(v) ? v : null;
}

/** A value as one line of text for a list or agenda field: '' when there is nothing to show. */
function fieldText(v) {
  if (v == null || isObj(v)) return '';
  const s = formatValue(v, 'text');
  return Array.isArray(v) && s === EMPTY ? '' : s;
}

const emptyNotice = () => el('p', 'dash-empty', WIDGET_TEXTS.no_items);

// ---------------------------------------------------------------- tags
/** The tag colours of a widget as a Map tag -> class: own keys only, known colours only. */
function tagColors(raw) {
  const map = new Map();
  if (!isObj(raw)) return map;
  for (const tag of Object.keys(raw)) {
    const colour = raw[tag];
    if (typeof colour === 'string' && own(TAG_CLASSES, colour)) map.set(tag, TAG_CLASSES[colour]);
  }
  return map;
}

function tagEl(text, colors) {
  const chip = el('span', 'dash-tag', text);
  if (colors.has(text)) chip.classList.add(colors.get(text));
  return chip;
}

// ---------------------------------------------------------------- kpi
function kpiBody(w, data, state) {
  const format = FORMATS.has(w.format) ? w.format : 'number';
  const v = valueAt(data, w.value);
  const unit = str(w.unit);
  let value;
  let shownUnit = unit;
  // numbers in the page's locale (charts.js writes en-US): the compact form from 10,000
  if (isNum(v) && format === 'number') value = kpiNumber(v, state.locale);
  else if (isNum(v) && format === 'percent') { value = kpiNumber(v, state.locale); shownUnit = unit || '%'; }
  else value = v == null ? null : formatValue(v, format, state.locale, state.timeZone);
  const delta = valueAt(data, w.delta);
  const trend = valueAt(data, w.trend);
  const tile = kpiTile({
    value,
    unit: shownUnit,
    delta: isNum(delta) ? delta : undefined,
    delta_label: str(w.delta_label),
    better: w.better === 'higher' || w.better === 'lower' ? w.better : undefined,
    trend: Array.isArray(trend) ? trend : undefined,
  }, { theme: state.theme });
  // the delta in the locale too: its text and the name charts.js gave it
  const dv = tile.querySelector('.kpi-delta-value');
  if (dv && isNum(delta)) {
    const en = dv.textContent;
    const local = `${delta > 0 ? '+' : delta < 0 ? '−' : '±'}${kpiNumber(Math.abs(delta), state.locale)}${shownUnit === '%' ? '%' : ''}`;
    dv.textContent = local;
    const box = dv.parentElement;
    const label = box?.getAttribute('aria-label');
    if (label) box.setAttribute('aria-label', label.replace(en, local));
  }
  return tile;
}

// ---------------------------------------------------------------- table
function tableBody(w, data, state) {
  const items = listAt(data, w.items);
  if (!items || !items.length) return emptyNotice();
  const cols = Array.isArray(w.columns) ? w.columns.filter(isObj) : [];
  const labels = cols.map((c, j) => str(c.label) || `Column ${j + 1}`);
  const formats = cols.map((c) => (FORMATS.has(c.format) ? c.format : 'text'));
  const raw = items.map((item) => cols.map((c) => valueAt(item, c.path)));
  const rows = raw.map((r) => r.map((v, j) => formatValue(v, formats[j], state.locale, state.timeZone)));
  const view = dataTable({ columns: labels, rows });
  view.querySelectorAll('tbody tr').forEach((tr, i) => {
    [...tr.children].forEach((td, j) => { if (NUMERIC_FORMATS.has(formats[j]) && isNum(raw[i]?.[j])) td.classList.add('num'); });
  });
  return view;
}

// ---------------------------------------------------------------- charts
function xValue(v) {
  if (typeof v === 'string' || isNum(v)) return v;
  if (typeof v === 'boolean') return String(v);
  return null;
}

/** The chart in the form render/charts.js draws ({type, x, y, data: {columns, rows}}), or null without items. */
function chartModel(w, data, title) {
  const items = listAt(data, w.items);
  if (!items || !items.length) return null;
  const series = Array.isArray(w.y) ? w.y.filter(isObj) : [];
  // charts.js finds a series by its column name: a repeated label is told apart
  // (the series first, as the legend shows them; then the x column)
  const used = new Set();
  const unique = (name) => {
    let n = name;
    for (let k = 2; used.has(n); k += 1) n = `${name} (${k})`;
    used.add(n);
    return n;
  };
  const yNames = series.map((y, j) => unique(str(y.label) || `Series ${j + 1}`));
  const xName = unique(str(w.x_label) || str(w.x) || 'x');
  const rows = items.map((item) => [
    xValue(valueAt(item, w.x)),
    ...series.map((y) => { const v = valueAt(item, y.path); return isNum(v) ? v : null; }),
  ]);
  return {
    type: w.type,
    title, // the chart's accessible name (chartMarks.js reads it)
    x: xName,
    y: yNames,
    data: { columns: [xName, ...yNames], rows },
    stacked: STACKABLE.has(w.type) && w.stacked === true,
    unit: str(w.unit),
    format: CHART_FORMATS.has(w.format) ? w.format : 'number',
  };
}

// ---------------------------------------------------------------- list
function listBody(w, data) {
  const items = listAt(data, w.items);
  const rows = items ? items.filter(isObj) : [];
  if (!rows.length) return emptyNotice();
  const f = isObj(w.fields) ? w.fields : {};
  const colors = tagColors(w.tag_colors);
  const ul = el('ul', 'dash-list');
  for (const item of rows) {
    const li = el('li', 'dash-list-item');
    const main = el('div', 'dash-list-main');
    main.appendChild(el('span', 'dash-list-title', fieldText(valueAt(item, f.title)) || EMPTY));
    const sub = fieldText(valueAt(item, f.subtitle));
    if (sub) main.appendChild(el('span', 'dash-list-sub', sub));
    li.appendChild(main);
    const tag = fieldText(valueAt(item, f.tag));
    if (tag) li.appendChild(tagEl(tag, colors));
    const detail = fieldText(valueAt(item, f.detail));
    if (detail) li.appendChild(el('p', 'dash-list-detail', detail));
    ul.appendChild(li);
  }
  return ul;
}

// ---------------------------------------------------------------- agenda
function timeText(entry, day, f, state) {
  if (entry.allDay) return WIDGET_TEXTS.all_day;
  if (!entry.start) return '';
  const start = formatValue(valueAt(entry.item, f.start), 'time', state.locale, state.timeZone);
  if (!entry.end) return start;
  const sameDay = dayKey(entry.end, state.timeZone) === day;
  const end = formatValue(valueAt(entry.item, f.end), sameDay ? 'time' : 'datetime', state.locale, state.timeZone);
  return `${start} – ${end}`;
}

/** An item's details: the summary now, the labelled values on its first opening. */
function expandEl(item, expand) {
  const det = el('details', 'dash-agenda-more');
  det.appendChild(el('summary', null, WIDGET_TEXTS.details));
  det.addEventListener('toggle', () => {
    if (!det.open || det.querySelector(':scope > dl')) return;
    const dl = el('dl');
    for (const x of expand) {
      dl.appendChild(el('dt', null, str(x.label)));
      dl.appendChild(el('dd', null, fieldText(valueAt(item, x.path)) || EMPTY));
    }
    det.appendChild(dl);
  });
  return det;
}

function agendaBody(w, data, state) {
  const f = isObj(w.fields) ? w.fields : {};
  const groups = groupAgendaByDay(listAt(data, w.items), f, state.timeZone);
  if (!groups.length) return emptyNotice();
  const colors = tagColors(w.tag_colors);
  const expand = Array.isArray(w.expand) ? w.expand.filter(isObj) : [];
  const box = el('div', 'dash-agenda');
  for (const g of groups) {
    const day = el('div', 'dash-agenda-day');
    day.appendChild(el('h4', 'dash-agenda-date', g.day ? formatValue(g.day, 'date', state.locale, state.timeZone) : WIDGET_TEXTS.no_date));
    const ul = el('ul', 'dash-agenda-items');
    for (const entry of g.items) {
      const li = el('li', 'dash-agenda-item');
      li.appendChild(el('span', 'dash-agenda-time', timeText(entry, g.day, f, state)));
      const main = el('div', 'dash-agenda-main');
      const line = el('div', 'dash-agenda-line');
      line.appendChild(el('span', 'dash-agenda-title', fieldText(entry.title) || EMPTY));
      const tag = fieldText(entry.tag);
      if (tag) line.appendChild(tagEl(tag, colors));
      main.appendChild(line);
      const detail = fieldText(entry.detail);
      if (detail) main.appendChild(el('p', 'dash-agenda-detail', detail));
      if (expand.length) main.appendChild(expandEl(entry.item, expand));
      li.appendChild(main);
      ul.appendChild(li);
    }
    day.appendChild(ul);
    box.appendChild(day);
  }
  return box;
}

// ---------------------------------------------------------------- text
function textBody(w, data) {
  const box = el('div', 'dash-text-body');
  let parts;
  if (typeof w.text === 'string') parts = [w.text];
  else {
    const v = valueAt(data, w.value);
    if (Array.isArray(v)) parts = v.map((p) => (typeof p === 'string' ? p : fieldText(p) || EMPTY));
    else parts = [v == null || isObj(v) ? EMPTY : formatValue(v, 'text')];
    if (!parts.length) parts = [EMPTY];
  }
  for (const p of parts) box.appendChild(el('p', 'dash-text', p));
  return box;
}

// ---------------------------------------------------------------- the card
let uid = 0;

function card(widget, index, data, state) {
  const type = typeOf(widget);
  const w = isObj(widget) ? widget : {};
  const sec = el('section', `dash-card dash-v2 ${TYPE_CLASS[type]}${w.size === 2 ? ' size-2' : ''}`);
  const head = el('header', 'dash-card-head');
  const title = str(w.title) || `Widget ${index + 1}`;
  const h = el('h3', 'dash-card-title', title);
  h.id = `dash-wg-${++uid}`;
  sec.setAttribute('aria-labelledby', h.id);
  head.appendChild(h);
  const body = el('div', 'dash-card-body');
  sec.append(head, body);
  const chart = CHARTS.has(type) ? chartModel(w, data, title) : null;
  let showTable = false;
  let lastWidth = 0;
  const render = () => {
    if (type === 'kpi') body.replaceChildren(kpiBody(w, data, state));
    else if (type === 'table') body.replaceChildren(tableBody(w, data, state));
    else if (type === 'list') body.replaceChildren(listBody(w, data));
    else if (type === 'agenda') body.replaceChildren(agendaBody(w, data, state));
    else if (type === 'text') body.replaceChildren(textBody(w, data));
    else if (CHARTS.has(type)) {
      if (!chart) { body.replaceChildren(emptyNotice()); return; }
      if (showTable) { body.replaceChildren(dataTable(chart.data, { format: chart.format, unit: chart.unit, columns: chart.y })); return; }
      const width = Math.round(body.clientWidth || state.width || FALLBACK_WIDTH);
      lastWidth = width;
      try { body.replaceChildren(chartView(chart, { theme: state.theme, width })); } catch {
        body.replaceChildren(el('p', 'viewer-muted', WIDGET_TEXTS.chart_failed));
      }
    } else body.replaceChildren(el('p', 'dash-unsupported', WIDGET_TEXTS.unsupported));
  };
  if (chart) {
    const toggle = el('button', 'btn small dash-toggle', WIDGET_TEXTS.table);
    toggle.type = 'button';
    toggle.setAttribute('aria-pressed', 'false');
    toggle.setAttribute('aria-label', toggleLabel(title, false));
    toggle.addEventListener('click', () => {
      showTable = !showTable;
      toggle.setAttribute('aria-pressed', String(showTable));
      toggle.setAttribute('aria-label', toggleLabel(title, showTable));
      toggle.textContent = showTable ? WIDGET_TEXTS.chart : WIDGET_TEXTS.table;
      render();
    });
    head.appendChild(toggle);
  }
  if (typeof w.note === 'string' && w.note) sec.appendChild(el('p', 'dash-note', w.note));
  try { render(); } catch { body.replaceChildren(el('p', 'dash-unsupported', WIDGET_TEXTS.unsupported)); }
  return {
    id: typeof w.id === 'string' ? w.id : null,
    el: sec,
    body,
    render,
    resized: () => { if (chart && !showTable && Math.abs((body.clientWidth || 0) - lastWidth) > 8) render(); },
  };
}

function stateOf({ theme = 'light', width, locale, timeZone } = {}) {
  return { theme, width, locale, timeZone };
}

function observe(root, cards) {
  if (typeof ResizeObserver !== 'function' || !cards.length) return;
  const ro = new ResizeObserver(() => { if (!root.isConnected) { ro.disconnect(); return; } cards.forEach((c) => c.resized()); });
  cards.forEach((c) => ro.observe(c.body));
}

/** One widget as a card; el.setTheme(theme) re-renders it in the other palette. */
export function renderWidget(widget, data, opts = {}) {
  const state = stateOf(opts);
  const c = card(widget, 0, data, state);
  observe(c.el, [c]);
  c.el.setTheme = (t) => {
    if (t === state.theme) return;
    state.theme = t;
    c.render();
  };
  return c.el;
}

/** The widgets that are not hidden, in layout order, as the dashboard grid. */
export function renderWidgets(layout, data, opts = {}) {
  const state = stateOf(opts);
  const root = el('div', 'dash-grid');
  const widgets = isObj(layout) && Array.isArray(layout.widgets) ? layout.widgets : [];
  const cards = [];
  widgets.forEach((w, i) => { if (!(isObj(w) && w.hidden === true)) cards.push(card(w, i, data, state)); });
  for (const c of cards) root.appendChild(c.el);
  if (!cards.length) root.appendChild(el('p', 'viewer-muted dash-empty', WIDGET_TEXTS.all_hidden));
  root._cards = cards.map((c) => ({ id: c.id, el: c.el }));
  observe(root, cards);
  root.setTheme = (t) => {
    if (t === state.theme) return;
    state.theme = t;
    cards.forEach((c) => c.render());
  };
  return root;
}
