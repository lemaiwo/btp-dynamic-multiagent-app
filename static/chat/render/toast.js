// The web chat's one toast (app.js's notify, the "Dashboard saved." toast of
// render/dashboardSave.js): a text, and optionally an action link, in a toast
// box. The text and the link's label are text, never markup.

function el(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = text;
  return n;
}

/**
 * The web chat's one toast: `text` in `box` (the page's #toasts, made when
 * missing), gone after 4.5 s. With `action` ({label, href}) it carries a link,
 * lasts 8 s and is kept while the pointer or the focus is on it.
 */
export function showToast(text, { kind = 'info', action = null, box = null } = {}) {
  let into = box || document.getElementById('toasts');
  if (!into) {
    into = el('div', 'toasts');
    into.id = 'toasts';
    into.setAttribute('aria-live', 'polite');
    document.body.appendChild(into);
  }
  const t = el('div', `toast ${kind}`, text);
  const gone = () => { t.classList.add('out'); setTimeout(() => t.remove(), 300); };
  into.appendChild(t);
  if (!action) { setTimeout(gone, 4500); return t; }
  t.classList.add('has-action');
  t.append(' ');
  const link = el('a', 'toast-open', action.label);
  link.href = action.href;
  link.addEventListener('click', () => gone());
  t.appendChild(link);
  let timer = null;
  const arm = () => { clearTimeout(timer); timer = setTimeout(gone, 8000); };
  t.addEventListener('mouseenter', () => clearTimeout(timer));
  t.addEventListener('focusin', () => clearTimeout(timer));
  t.addEventListener('mouseleave', arm);
  t.addEventListener('focusout', arm);
  arm();
  return t;
}
