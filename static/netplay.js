import { $, escapeHtml } from './util.js';
import { api, notify } from './state.js';
import { openDialog, closeDialog } from './dialogs.js';
import { t } from './i18n.js';

// FE-140: ticket for the lobby request, so a stale reply cannot repaint the dialog.
let lobbySeq = 0;

function address(row) {
  const host = String(row.host || '');
  // FE-140: an IPv6 literal has to be bracketed, or `host:port` is unreadable --
  // `2001:db8::1:55435` looks like one long address with no port at all, and it
  // is not a form RetroArch accepts either.
  const bracketed = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host;
  return `${bracketed}:${row.port}`;
}

async function openNetplay() {
  const dialog = $('netplayDialog');
  const target = $('netplayLobby');
  // FE-140: two opens (the Big Box menu button and the Tools entry) can be in
  // flight at once and the slower reply used to paint over the newer one.
  const request = ++lobbySeq;
  target.innerHTML = `<p class="description">${escapeHtml(t('netplay.loading'))}</p>`;
  if (!dialog.open) openDialog(dialog);
  try {
    const result = await api('/api/v2/netplay/lobby');
    if (request !== lobbySeq) return;
    if (!result.available) {
      target.innerHTML = `<p class="description">${escapeHtml(result.error || t('netplay.unavailable'))}</p>`;
      return;
    }
    target.innerHTML = result.rows.length ? result.rows.map(row => `<div class="storefront-row"><div><strong>${escapeHtml(row.game || t('netplay.room'))}</strong><small>${escapeHtml(row.nick || '')} · ${escapeHtml(row.core || '')} · ${escapeHtml(t('netplay.players', { count: Number(row.players) || 0 }))}</small></div><span><code>${escapeHtml(address(row))}</code> <button type="button" class="icon-button" data-netplay-copy="${escapeHtml(address(row))}">${escapeHtml(t('netplay.copy'))}</button></span></div>`).join('') : `<p class="description">${escapeHtml(t('netplay.empty'))}</p>`;
    target.querySelectorAll('[data-netplay-copy]').forEach(button => button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(button.dataset.netplayCopy);
        notify(t('notify.netplay.copied'));
      } catch (error) { notify(error.message); }
    });
  } catch (error) {
    if (request !== lobbySeq) return;
    target.innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
  }
}

function bindNetplay() {
  const button = $('netplayButton');
  if (button) button.onclick = openNetplay;
  const bigBoxButton = $('bigBoxNetplay');
  if (bigBoxButton) bigBoxButton.onclick = () => {
    const menu = $('bigBoxMenu');
    if (menu) menu.hidden = true;
    openNetplay();
  };
  const close = $('closeNetplay');
  if (close) close.onclick = () => closeDialog($('netplayDialog'));
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bindNetplay, { once: true });
else bindNetplay();

export { openNetplay };
