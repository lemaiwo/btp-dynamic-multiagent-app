// The sign-in of a connector: a window opened by `window.open` INSIDE the
// click (a browser blocks one opened later), then the list re-read every 2 s
// while the window is open, at most 5 minutes. Used by the Connectors page and
// by the "Sign in" button of a connector part in a conversation.

import * as api from './api.js';
import { normalizeConnectors, signInPath, SIGN_IN_STATUSES } from './connectors.js';

export const POLL_MS = 2000;
export const MAX_MS = 5 * 60 * 1000;
const running = new Map(); // connector id -> handle

/**
 * startSignIn(id, {onUpdate(list), onEnd(reason, item)}) -> handle | null
 * null: the window was blocked. `reason`: 'connected' (the connector's status
 * no longer asks for a sign-in), 'closed' (the window closed first; one last
 * read was made), 'timeout' (5 minutes) or 'stopped'. Call it synchronously
 * from the click handler.
 */
export function startSignIn(id, {
  onUpdate = () => {}, onEnd = () => {},
  open = (url) => window.open(url, 'connector_signin', 'width=520,height=720'),
  list = api.listConnectors, now = () => Date.now(),
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (t) => clearTimeout(t),
  pollMs = POLL_MS, maxMs = MAX_MS,
} = {}) {
  const key = String(id);
  running.get(key)?.stop();
  const win = open(signInPath(key));
  if (!win) return null;
  const started = now();
  let timer = null;
  let done = false;
  const finish = (reason, item = null) => {
    if (done) return;
    done = true;
    if (timer != null) clearTimer(timer);
    if (running.get(key) === handle) running.delete(key);
    onEnd(reason, item);
  };
  async function read() {
    try {
      const data = normalizeConnectors(await list());
      onUpdate(data);
      return data.items.find((i) => i.id === key) || null;
    } catch { return undefined; }
  }
  async function tick() {
    timer = null;
    if (done) return;
    const closed = !!win.closed;
    const item = await read();
    if (done) return;
    if (item && !SIGN_IN_STATUSES.has(item.status)) { finish('connected', item); return; }
    if (closed) { finish('closed', item || null); return; }
    if (now() - started >= maxMs) { finish('timeout', item || null); return; }
    timer = setTimer(tick, pollMs);
  }
  const handle = { stop: () => finish('stopped'), window: win };
  running.set(key, handle);
  timer = setTimer(tick, pollMs);
  return handle;
}

/** Is a sign-in of this connector in progress? */
export const signingIn = (id) => running.has(String(id));
