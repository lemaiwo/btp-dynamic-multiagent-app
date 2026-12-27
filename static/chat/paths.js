// Dashboard bindings: the browser's copy of agents/json_paths.py
// (`parse_binding`, `resolve`). A binding is written by a model, stored and
// resolved here against data an agent handed in:
//
//   name(.name|[n])*     name = [A-Za-z_][A-Za-z0-9_]{0,63}
//                        n    = 0 or [1-9][0-9]{0,3}
//                        at most 200 characters
//
// `resolve` walks only what a binding names: an OWN key of a plain object
// (never the prototype: `__proto__`, `constructor`, `toString` find nothing
// unless the data holds them as its own keys) and an index of an array. The
// shared case table tests/fixtures/json_paths_cases.json holds both sides to
// the same answers. Pure: no DOM, no fetch.

export const MAX_BINDING_CHARS = 200;
/** The one text of a refused binding; it never repeats the path. */
export const INVALID_PATH = 'not a valid path';

const NAME = '[A-Za-z_][A-Za-z0-9_]{0,63}';
const INDEX = '\\[(?:0|[1-9][0-9]{0,3})\\]';
// No `u`/`m` flag: `$` is the end of the text, never before a line feed.
export const BINDING_RE = new RegExp(`^${NAME}(?:\\.${NAME}|${INDEX})*$`);
const STEP_RE = new RegExp(`\\.?(${NAME})|\\[([0-9]+)\\]`, 'g');

const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

/** The steps of a binding: a string per key, a number per index. Throws Error(INVALID_PATH). */
export function parseBinding(path) {
  if (typeof path !== 'string' || path.length > MAX_BINDING_CHARS || !BINDING_RE.test(path)) {
    throw new Error(INVALID_PATH);
  }
  const steps = [];
  for (const m of path.matchAll(STEP_RE)) steps.push(m[1] !== undefined ? m[1] : Number(m[2]));
  return steps;
}

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);

function walk(data, steps) {
  let current = data;
  for (const step of steps) {
    if (typeof step === 'number') {
      if (!Array.isArray(current) || !Number.isInteger(step) || step < 0 || step >= current.length) return [false, null];
      current = current[step];
    } else if (typeof step === 'string') {
      if (!isObject(current) || !own(current, step)) return [false, null];
      current = current[step];
    } else return [false, null];
  }
  return [true, current === undefined ? null : current];
}

/**
 * [found, value] of a binding in `data`; never throws. `path` is the
 * binding's text or the steps `parseBinding` gave. A path that is no binding,
 * or steps of another form (a negative index, an index first), find nothing.
 */
export function resolve(data, path) {
  if (Array.isArray(path)) {
    if (!path.length || typeof path[0] !== 'string') return [false, null];
    return walk(data, path);
  }
  let steps;
  try { steps = parseBinding(path); } catch { return [false, null]; }
  return walk(data, steps);
}
