// Bootstrap of the inbox page (templates/inbox.html): the theme menu shared
// with the web chat, the "Session expired" banner, toasts, and the page.

import { setUnauthorizedHandler } from './api.js';
import { createThemeMenu } from '../chat/render/themeMenu.js';
import { createInboxPage } from './page.js';

createThemeMenu(document.getElementById('theme'), document.getElementById('theme-menu'));

const banner = document.getElementById('banner');
setUnauthorizedHandler(() => { banner.hidden = false; });
document.getElementById('reload').addEventListener('click', () => location.reload());

const toasts = document.getElementById('toasts');
function notify(text, kind = 'info') {
  const t = document.createElement('div');
  t.className = `toast ${kind}`;
  t.textContent = text;
  toasts.appendChild(t);
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 300); }, 4500);
}

createInboxPage(document.getElementById('inbox'), { notify }).start();
