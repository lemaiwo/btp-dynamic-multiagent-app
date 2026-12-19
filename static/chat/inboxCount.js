// The waiting count behind the sidebar's Inbox link (approvers only): read
// once at load and again whenever the tab becomes visible, never on a timer
// (the inbox app itself, ui5-inbox, polls). A 401 or 403 ends the watching; an answer
// that is no count reads as unknown (null).

export function watchInboxCount({ getCount, onCount, doc = document }) {
  let stopped = false;
  let busy = false;

  async function read() {
    if (stopped || busy) return;
    busy = true;
    try {
      const res = await getCount();
      const n = res?.waiting;
      onCount(Number.isInteger(n) && n >= 0 ? n : null);
    } catch (e) {
      if (e?.status === 401 || e?.status === 403) stop();
      onCount(null);
    } finally {
      busy = false;
    }
  }
  function onVisibility() {
    if (doc.visibilityState !== 'hidden') read();
  }
  function stop() {
    stopped = true;
    doc.removeEventListener('visibilitychange', onVisibility);
  }

  doc.addEventListener('visibilitychange', onVisibility);
  read();
  return { read, stop };
}
