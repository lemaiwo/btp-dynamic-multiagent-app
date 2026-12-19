// The theme menu of the web chat and the inbox: a button that opens a menu of
// radio items (THEMES, grouped); the choice is remembered in localStorage by
// theme.js, so both pages follow the same choice. Applies the theme at once.

import { initTheme, setTheme, onSkinChange, THEMES } from '../theme.js';

/**
 * Wire `button` to `menu` (an empty element, moved into <body>: a top bar's
 * backdrop-filter would make a fixed menu position against the bar instead
 * of the viewport). Answers {close}.
 */
export function createThemeMenu(button, menu) {
  document.body.appendChild(menu);
  menu.classList.add('menu', 'theme-menu');
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', 'Theme');
  menu.hidden = true;
  button.setAttribute('aria-haspopup', 'menu');
  button.setAttribute('aria-expanded', 'false');
  if (menu.id) button.setAttribute('aria-controls', menu.id);
  const items = [];
  let group = null;
  for (const t of THEMES) {
    if (t.group !== group) {
      group = t.group;
      const h = document.createElement('div');
      h.className = 'menu-group';
      h.setAttribute('role', 'presentation');
      h.textContent = group;
      menu.appendChild(h);
    }
    const b = document.createElement('button');
    b.type = 'button';
    b.setAttribute('role', 'menuitemradio');
    b.dataset.themeId = t.id;
    b.tabIndex = -1;
    const sw = document.createElement('span');
    sw.className = 'theme-swatch';
    sw.dataset.swatch = t.id;
    sw.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = t.label;
    b.append(sw, label);
    menu.appendChild(b);
    items.push(b);
  }

  function reflect(id, mode) {
    const t = THEMES.find((x) => x.id === id);
    button.setAttribute('aria-label', `Theme: ${t ? t.label : id}`);
    button.title = `Theme: ${t ? t.label : id}`;
    button.dataset.theme = mode;
    for (const b of items) b.setAttribute('aria-checked', String(b.dataset.themeId === id));
  }
  onSkinChange(reflect);
  initTheme();

  function close(refocus = false) {
    if (menu.hidden) return;
    menu.hidden = true;
    button.setAttribute('aria-expanded', 'false');
    if (refocus) button.focus();
  }
  function open() {
    menu.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    const r = button.getBoundingClientRect();
    menu.style.top = `${Math.max(8, Math.min(r.bottom + 4, window.innerHeight - menu.offsetHeight - 8))}px`;
    menu.style.left = `${Math.max(8, Math.min(r.right - menu.offsetWidth, window.innerWidth - menu.offsetWidth - 8))}px`;
    (items.find((b) => b.getAttribute('aria-checked') === 'true') || items[0]).focus();
  }
  button.addEventListener('click', () => { if (menu.hidden) open(); else close(); });
  menu.addEventListener('click', (e) => {
    const b = e.target.closest('[data-theme-id]');
    if (!b) return;
    setTheme(b.dataset.themeId);
    close(true);
  });
  menu.addEventListener('keydown', (e) => {
    const i = items.indexOf(document.activeElement);
    const n = items.length;
    if (e.key === 'Escape') { e.preventDefault(); close(true); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % n].focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); items[(i - 1 + n) % n].focus(); }
    else if (e.key === 'Home') { e.preventDefault(); items[0].focus(); }
    else if (e.key === 'End') { e.preventDefault(); items[n - 1].focus(); }
    else if (e.key === 'Tab') close();
  });
  document.addEventListener('pointerdown', (e) => {
    if (!menu.hidden && !menu.contains(e.target) && !button.contains(e.target)) close();
  });
  window.addEventListener('resize', () => close());
  return { close };
}
