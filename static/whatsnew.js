/* What's New + rotating tips (S8). Keep the release surface local and dismissible. */
import { $, escapeHtml } from './util.js';
import { t } from './i18n.js';
import { openDialog, closeDialog } from './dialogs.js';
import { AppState } from './state.js';

// The current release's highlights: whats_new.<name>_title / _body. Update this
// list with the strings each release; the title shows the live version, so
// stale cards here are a false claim (ADR 0064).
const HIGHLIGHTS = ['continue_shelf', 'bookmarks_resume', 'save_history', 'direct_imports', 'library_matching'];

const HIGHLIGHT_ACTIONS = {
  continue_shelf: [
    { action: 'continue', labelKey: 'whats_new.continue_shelf_action' },
  ],
  bookmarks_resume: [
    { action: 'moments', labelKey: 'whats_new.bookmarks_resume_action' },
  ],
  save_history: [
    { action: 'save_history', labelKey: 'whats_new.save_history_action' },
  ],
  direct_imports: [
    { action: 'launchbox', labelKey: 'whats_new.direct_imports_launchbox_action' },
    { action: 'esde', labelKey: 'whats_new.direct_imports_esde_action' },
  ],
  library_matching: [
    { action: 'library_matching', labelKey: 'whats_new.library_matching_action' },
  ],
};

const TIPS = [
  'whats_new.tip_continue',
  'whats_new.tip_migration',
  'whats_new.tip_search',
  'whats_new.tip_clip',
  'whats_new.tip_time_machine',
  'whats_new.tip_big_box',
  'whats_new.tip_defs',
  'whats_new.tip_about',
];

let dialog = null;
let tipIndex = 0;

function loadTipIndex() {
  try {
    const value = Number(localStorage.getItem('openbox-tip-index'));
    return Number.isInteger(value) && value >= 0 ? value % TIPS.length : 0;
  } catch { return 0; }
}

function saveTipIndex() {
  try { localStorage.setItem('openbox-tip-index', String(tipIndex)); } catch { /* storage unavailable */ }
}

function ensureDialog() {
  if (dialog) return dialog;
  dialog = document.createElement('dialog');
  dialog.id = 'whatsNewDialog';
  dialog.className = 'whats-new-dialog';
  dialog.setAttribute('aria-modal', 'true');
  document.body.appendChild(dialog);
  dialog.addEventListener('cancel', event => { event.preventDefault(); closeDialog(dialog); });
  return dialog;
}

/* The title carries a {version} placeholder so it can never go stale again:
   two releases shipped while every locale still hardcoded "1.11". The live
   version comes from the settings payload the page already loaded.
   FE-121: the substitution goes through t()'s own `{placeholder}` interpolation
   instead of a hand-rolled `.replace`, so the one mechanism every other string
   uses also covers a locale that reorders or repeats the placeholder. */
function titleText() {
  const version = AppState?.appSettings?.version;
  return t('whats_new.title', { version: typeof version === 'string' ? version : '' });
}

function closeAndRun(dialogEl, fn) {
  if (!dialogEl) { fn(); return; }
  if (dialogEl.open && typeof dialogEl.close === 'function') {
    dialogEl.addEventListener('close', () => fn(), { once: true });
    dialogEl.close();
  } else {
    dialogEl.removeAttribute('open');
    fn();
  }
}

function firstVisibleGame() {
  const games = Array.isArray(AppState?.games) ? AppState.games : [];
  return games.find(game => game.id === AppState.selectedId && !game.hidden)
    || games.find(game => !game.hidden)
    || null;
}

function openSessionsSettingsFallback() {
  $('toolsButton')?.focus?.();
  $('settingsButton')?.click();
  const settingsDialog = $('settingsDialog');
  const selectSessions = () => {
    const nav = settingsDialog?.querySelector('[data-settings-category="sessions"]');
    if (nav instanceof HTMLElement) {
      nav.click();
      nav.focus({ preventScroll: true });
    }
  };
  if (settingsDialog?.open) {
    selectSessions();
  } else if (settingsDialog && typeof MutationObserver === 'function') {
    const observer = new MutationObserver(() => {
      if (!settingsDialog.open) return;
      observer.disconnect();
      selectSessions();
    });
    observer.observe(settingsDialog, { attributes: true, attributeFilter: ['open'] });
    setTimeout(() => observer.disconnect(), 2000);
  }
}

function runHighlightAction(action) {
  if (action === 'continue') {
    document.dispatchEvent(new CustomEvent('app:palette-show-continue'));
    const target = $('homeHeroPlay')
      || document.querySelector('#homeHero button:not([disabled])')
      || $('emptyScanFolder')
      || document.querySelector('#grid [data-game]')
      || $('libraryButton');
    if (target instanceof HTMLElement) target.focus();
    return;
  }
  if (action === 'moments') {
    const game = firstVisibleGame();
    if (!game) { openSessionsSettingsFallback(); return; }
    document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId: game.game_id || game.id } }));
    const momentsTab = $('momentsTab');
    if (momentsTab) {
      momentsTab.click();
      momentsTab.focus();
      $('detailsMoments')?.scrollIntoView?.({ block: 'nearest' });
    } else {
      openSessionsSettingsFallback();
    }
    return;
  }
  if (action === 'save_history') {
    const game = firstVisibleGame();
    if (!game) { openSessionsSettingsFallback(); return; }
    document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId: game.game_id || game.id } }));
    const historyButton = $('saveHistory');
    if (historyButton) {
      historyButton.click();
    } else {
      openSessionsSettingsFallback();
    }
    return;
  }
  if (action === 'launchbox') {
    $('addMenuButton')?.focus?.();
    document.dispatchEvent(new CustomEvent('app:palette-import-launchbox'));
    return;
  }
  if (action === 'esde') {
    $('addMenuButton')?.focus?.();
    document.dispatchEvent(new CustomEvent('app:palette-import-esde'));
    return;
  }
  if (action === 'library_matching') {
    $('metadataButton')?.click();
    const target = $('matchReviewStartLibrary') || $('matchReviewDownloadDb');
    if (target instanceof HTMLElement && !target.hidden) target.focus();
  }
}

function renderCardActions(name) {
  const actions = HIGHLIGHT_ACTIONS[name] || [];
  if (!actions.length) return '';
  return `<div class="whats-new-card-actions">${actions.map(item => `<button type="button" class="icon-button" data-whats-new-action="${escapeHtml(item.action)}">${escapeHtml(t(item.labelKey))}</button>`).join('')}</div>`;
}

function render() {
  ensureDialog();
  const tipKey = TIPS[tipIndex % TIPS.length];
  // FE-122: `wireDialogFocus` points `aria-labelledby` at `${dialog.id}Title` on
  // the first open, and this innerHTML replacement is the only thing that ever
  // rewrites the heading. Without the id, Next tip / `localechange` / a reopen
  // left the dialog naming an element that no longer existed.
  dialog.innerHTML = `<div class="dialog-head"><h2 id="whatsNewDialogTitle">${escapeHtml(titleText())}</h2><button type="button" class="icon-button" data-whats-new-close aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="whats-new-content"><p class="description">${escapeHtml(t('whats_new.intro'))}</p><div class="whats-new-highlights">${HIGHLIGHTS.map(name => `<article class="detail-card"><h3>${escapeHtml(t(`whats_new.${name}_title`))}</h3><p>${escapeHtml(t(`whats_new.${name}_body`))}</p>${renderCardActions(name)}</article>`).join('')}</div><section class="whats-new-tip detail-card"><div class="dialog-head"><h3>${escapeHtml(t('whats_new.tip_label'))}</h3><button type="button" class="icon-button" data-whats-new-next>${escapeHtml(t('whats_new.next_tip'))}</button></div><p>${escapeHtml(t(tipKey))}</p></section></div><div class="dialog-actions"><button type="button" class="primary" data-whats-new-close>${escapeHtml(t('whats_new.dismiss'))}</button></div>`;
  dialog.querySelectorAll('[data-whats-new-close]').forEach(button => { button.onclick = () => closeDialog(dialog); });
  dialog.querySelectorAll('[data-whats-new-action]').forEach(button => {
    button.onclick = () => closeAndRun(dialog, () => runHighlightAction(button.dataset.whatsNewAction));
  });
  dialog.querySelector('[data-whats-new-next]').onclick = () => {
    tipIndex = (tipIndex + 1) % TIPS.length;
    saveTipIndex();
    render();
    dialog.querySelector('[data-whats-new-next]')?.focus();
  };
}

function openWhatsNew() {
  tipIndex = loadTipIndex();
  render();
  if (!dialog.open) openDialog(dialog);
}

function initWhatsNew() {
  tipIndex = loadTipIndex();
  $('whatsNewButton')?.addEventListener('click', openWhatsNew);
  document.addEventListener('app:palette-open-whats-new', openWhatsNew);
  document.addEventListener('localechange', () => { if (dialog?.open) render(); });
  window.OpenBoxWhatsNew = { open: openWhatsNew, nextTip: () => { tipIndex = (tipIndex + 1) % TIPS.length; saveTipIndex(); if (dialog?.open) render(); } };
}

export { initWhatsNew, openWhatsNew };
