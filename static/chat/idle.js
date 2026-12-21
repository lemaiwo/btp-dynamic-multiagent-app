// The idle rule of the app's background traffic (as in ui5-admin and
// ui5-inbox): poll and keep a live stream only while the page is visible AND
// there was pointer or key input in the last 10 minutes, so an open tab that
// nobody looks at does not keep the approuter session alive. A stopped poll
// starts again with one poll on the next input or when the tab becomes visible.

export const IDLE_MS = 10 * 60 * 1000;
const INPUT_EVENTS = ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart'];

/**
 * createIdleWatch({idleMs, now, doc}) -> {active(), onWake(fn), onIdle(fn), input(), dispose()}
 * `active()`: visible and input within `idleMs`. `onWake(fn)`: called on input
 * after an idle spell and whenever the tab becomes visible. `onIdle(fn)`: called
 * once when the page turns idle (no input for `idleMs`) or hidden.
 */
export function createIdleWatch({ idleMs = IDLE_MS, now = () => Date.now(), doc = document } = {}) {
  let last = now();
  let awake = true;
  let timer = null;
  const wakes = new Set();
  const idles = new Set();
  const visible = () => doc.visibilityState !== 'hidden';
  const active = () => visible() && now() - last < idleMs;
  const fire = (set) => { for (const fn of [...set]) { try { fn(); } catch { /* a listener's own problem */ } } };

  function arm() {
    clearTimeout(timer);
    timer = null;
    if (!awake) return;
    timer = setTimeout(check, Math.max(0, idleMs - (now() - last)) + 25);
  }
  function check() {
    timer = null;
    if (active()) { arm(); return; }
    sleep();
  }
  function sleep() {
    clearTimeout(timer);
    timer = null;
    if (!awake) return;
    awake = false;
    fire(idles);
  }
  function input() {
    last = now();
    if (!visible() || awake) return;
    awake = true;
    arm();
    fire(wakes);
  }
  function onVisibility() {
    if (!visible()) { sleep(); return; }
    awake = active();
    if (awake) arm();
    fire(wakes);
  }
  for (const type of INPUT_EVENTS) doc.addEventListener(type, input, { capture: true, passive: true });
  doc.addEventListener('visibilitychange', onVisibility);
  arm();

  return {
    active,
    input,
    onWake(fn) { wakes.add(fn); return () => wakes.delete(fn); },
    onIdle(fn) { idles.add(fn); return () => idles.delete(fn); },
    dispose() {
      clearTimeout(timer);
      for (const type of INPUT_EVENTS) doc.removeEventListener(type, input, { capture: true });
      doc.removeEventListener('visibilitychange', onVisibility);
      wakes.clear();
      idles.clear();
    },
  };
}

/**
 * createIdlePoll(fn, intervalMs, watch) -> {start(), stop(), running()}
 * Calls `fn` every `intervalMs` while `watch.active()`; a beat that finds the
 * page idle stops the chain (no timer left). A wake of the watch polls once
 * and starts the chain again.
 */
export function createIdlePoll(fn, intervalMs, watch) {
  let timer = null;
  let on = false;
  let off = null;
  const call = () => { try { Promise.resolve(fn()).catch(() => {}); } catch { /* keep polling */ } };
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(beat, intervalMs);
  }
  function beat() {
    timer = null;
    if (!on || !watch.active()) return; // stopped: the next wake starts it again
    call();
    schedule();
  }
  return {
    start() {
      if (on) return;
      on = true;
      off = watch.onWake(() => {
        if (!on) return;
        call();
        if (!timer && watch.active()) schedule();
      });
      schedule();
    },
    stop() {
      on = false;
      clearTimeout(timer);
      timer = null;
      off?.();
      off = null;
    },
    running: () => timer != null,
  };
}
