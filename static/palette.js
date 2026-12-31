/* Command palette (T4): deterministic game search plus real application actions. */
import { $, escapeHtml } from './util.js';
import { AppState, api, notify } from './state.js';
import { openDialog, closeDialog } from './dialogs.js';
import { launch } from './sessions.js';
import { t } from './i18n.js';
import { searchWithFallback } from './library.js';
import { SHORTCUTS } from './navigation.js';

const ACTIONS = [
  { id: 'help', label: () => t('help.title'), event: 'open-help' },
  { id: 'settings', label: () => t('tools.settings'), event: 'open-settings' },
  { id: 'time-machine', label: () => t('tools.time_machine'), event: 'open-time-machine' },
  { id: 'bigbox', label: () => t('nav.big_box'), event: 'open-bigbox' },
  { id: 'arcade-room', label: () => t('tools.arcade_room'), event: 'open-arcade-room' },
  { id: 'household', label: () => t('tools.household'), event: 'open-household' },
  { id: 'whats-new', label: () => t('common.whats_new'), event: 'open-whats-new' },
  { id: 'artwork-doctor', label: () => t('tools.artwork_doctor'), event: 'artwork-doctor' },
  { id: 'import-launchbox', label: () => t('nav.add_menu_launchbox'), keywords: () => t('metadata.palette_keywords_launchbox'), event: 'import-launchbox' },
  { id: 'import-esde', label: () => t('nav.add_menu_esde'), keywords: () => t('metadata.palette_keywords_esde'), event: 'import-esde' },
  { id: 'surprise', label: () => t('library.surprise_me'), event: 'surprise' },
  { id: 'show-continue', label: () => t('continue.show_continue'), event: 'show-continue' },
  { id: 'search', label: () => t('common.search'), event: 'focus-search' },
];

let paletteDialog = null;
let paletteInput = null;
let paletteResults = null;
let previousFocus = null;
let selectedIndex = 0;
let resultRows = [];
let resultsRequest = 0;

// Recently chosen rows rank first (local usage counts, no telemetry).
const RECENT_KEY = 'openbox-palette-recent';
function recentCounts() {
  try { return JSON.parse(localStorage.getItem(RECENT_KEY) || '{}'); } catch { return {}; }
}
function rowKey(row) {
  if (row.type === 'game') return `game:${row.value.game_id || row.value.id}`;
  if (row.type === 'plugin-command') return `plugin-command:${row.value.plugin_id}:${row.value.id}`;
  return `${row.type}:${row.value.id || row.value.event || ''}`;
}
function rankRecent(rows) {
  const counts = recentCounts();
  return rows.map((row, index) => ({ row, index }))
    .sort((a, b) => (counts[rowKey(b.row)] || 0) - (counts[rowKey(a.row)] || 0) || a.index - b.index)
    .map(item => item.row);
}

function ensurePalette() {
  if (paletteDialog) return paletteDialog;
  paletteDialog = document.createElement('dialog');
  paletteDialog.id = 'commandPaletteDialog';
  paletteDialog.className = 'command-palette';
  paletteDialog.setAttribute('aria-modal', 'true');
  paletteDialog.innerHTML = `<div class="dialog-head"><h2>${escapeHtml(t('common.search'))}</h2><button type="button" class="icon-button" data-palette-close aria-label="${escapeHtml(t('common.cancel'))}">×</button></div><div class="form-grid"><label class="field wide"><span>${escapeHtml(t('common.search'))}</span><input type="search" id="commandPaletteInput" autocomplete="off" spellcheck="false"></label><div class="wide metadata-results" id="commandPaletteResults" role="listbox"></div></div>`;
  document.body.appendChild(paletteDialog);
  paletteInput = paletteDialog.querySelector('#commandPaletteInput');
  paletteResults = paletteDialog.querySelector('#commandPaletteResults');
  paletteDialog.querySelector('[data-palette-close]').onclick = closePalette;
  paletteDialog.addEventListener('cancel', event => { event.preventDefault(); closePalette(); });
  // FE-104: typing reset nothing, so a query typed after arrowing down to row
  // 5 opened on row 5 of the new result set instead of the first match.
  paletteInput.addEventListener('input', () => {
    selectedIndex = 0;
    renderResults();
  });
  paletteInput.addEventListener('keydown', handleKeydown);
  return paletteDialog;
}

function gameLabel(game) {
  const meta = [game.platform, game.progress].filter(Boolean).join(' · ');
  return meta ? `${game.name} · ${meta}` : String(game.name || '');
}

function shortcutRows() {
  return SHORTCUTS.map(shortcut => ({
    type: 'help',
    value: shortcut,
    label: `${shortcut.key} — ${t(shortcut.labelKey)}`,
  }));
}

// Plugins 2.0 (F1f): manifest `command` hooks listed under the `>` prefix.
let pluginCommandCache = null;
async function pluginCommandRows(query) {
  try {
    if (!pluginCommandCache) {
      const result = await api('/api/v2/plugins/commands');
      pluginCommandCache = result.commands || [];
    }
    return pluginCommandCache
      .filter(command => !query || String(command.label || '').toLowerCase().includes(query))
      .map(command => ({ type: 'plugin-command', value: command, label: `${command.plugin_id} · ${command.label}` }));
  } catch { return []; }
}
function matchesActionQuery(action, actionQuery) {
  if (!actionQuery) return true;
  const haystack = `${action.label()} ${action.keywords ? action.keywords() : ''}`.toLowerCase();
  return actionQuery.split(/\s+/).filter(Boolean).every(term => haystack.includes(term));
}

function filteredResults(query) {
  const text = String(query || '').trim().toLowerCase();
  if (text.startsWith('>')) {
    const actionQuery = text.slice(1).trim();
    const builtin = ACTIONS.filter(action => matchesActionQuery(action, actionQuery)).map(action => ({ type: 'action', value: action, label: action.label() }));
    return pluginCommandRows(actionQuery).then(pluginRows => [...builtin, ...pluginRows]);
  }
  if (text === '?') return shortcutRows();
  if (!text) return AppState.games.slice(0, 12).map(game => ({ type: 'game', value: game, label: gameLabel(game) }));
  return searchWithFallback(text, AppState.games).then(matches =>
    matches.slice(0, 20).map(game => ({ type: 'game', value: game, label: gameLabel(game) }))
  );
}

// FE-104: painting the rows is separate from fetching them. The arrow-key path
// used to call renderResults(), which re-ran the (possibly Worker-backed) search
// for the query that had already been resolved and then scrolled the *old* DOM,
// because the new rows had not been inserted yet.
function paintResults() {
  if (!paletteResults) return;
  selectedIndex = Math.max(0, Math.min(selectedIndex, resultRows.length - 1));
  paletteResults.innerHTML = resultRows.length ? resultRows.map((row, index) => `<button type="button" class="detail-card palette-row${index === selectedIndex ? ' active' : ''}" role="option" aria-selected="${index === selectedIndex}" data-palette-index="${index}">${escapeHtml(row.type === 'action' || row.type === 'plugin-command' ? `> ${row.label}` : row.label)}</button>`).join('') : `<p class="description">${escapeHtml(t('common.no_results'))}</p>`;
  paletteResults.querySelectorAll('[data-palette-index]').forEach(button => {
    button.onclick = () => choose(Number(button.dataset.paletteIndex));
  });
}

function scrollActiveRow() {
  paletteResults?.querySelector(`[data-palette-index="${selectedIndex}"]`)?.scrollIntoView({ block: 'nearest' });
}

async function renderResults() {
  if (!paletteResults) return;
  const request = ++resultsRequest;
  const rows = filteredResults(paletteInput.value);
  const resolved = await rows;
  // S29: `resultRows` was assigned *before* the staleness check, so a slow
  // earlier query overwrote the rows while the DOM still showed the newer
  // query's results. Ctrl+K, type "s", then "sonic", then Enter: the highlighted
  // row was Sonic and `choose()` ran against the stale "s" list -- launching a
  // different game than the one highlighted. The guard has to come first;
  // everything after it may only touch shared state.
  if (request !== resultsRequest || !paletteResults) return;
  resultRows = rankRecent(resolved);
  paintResults();
}

function handleKeydown(event) {
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const delta = event.key === 'ArrowDown' ? 1 : -1;
    selectedIndex = resultRows.length ? (selectedIndex + delta + resultRows.length) % resultRows.length : 0;
    paintResults();
    scrollActiveRow();
  } else if (event.key === 'Enter') {
    event.preventDefault();
    choose(selectedIndex);
  } else if (event.key === 'Escape') {
    event.preventDefault();
    closePalette();
  }
}

function choose(index) {
  const row = resultRows[index];
  if (!row) return;
  try {
    const counts = recentCounts();
    const key = rowKey(row);
    counts[key] = (counts[key] || 0) + 1;
    localStorage.setItem(RECENT_KEY, JSON.stringify(counts));
  } catch {}
  const runAction = () => {
    if (row.type === 'game') {
      AppState.selectedId = row.value.id;
      document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId: row.value.game_id || row.value.id } }));
      launch(row.value).catch(() => {});
      return;
    }
    if (row.type === 'help') return;
    if (row.type === 'plugin-command') {
      const command = row.value;
      api('/api/v2/plugins/command',{method:'POST',body:JSON.stringify({plugin_id:command.plugin_id,command:command.id})})
        .then(result => { notify(result.notification || t('plugins.cmd_done')); })
        .catch(error => { notify(error.message); });
      return;
    }
    document.dispatchEvent(new CustomEvent(`app:palette-${row.value.event}`));
  };
  if (paletteDialog?.open) {
    paletteDialog.addEventListener('close', runAction, { once: true });
    closePalette();
  } else {
    closePalette();
    runAction();
  }
}

function openPalette() {
  ensurePalette();
  // Plugin installs/enables can change commands while the app is open; each
  // open re-reads the list (and its epoch) instead of pinning a boot snapshot.
  pluginCommandCache = null;
  previousFocus = document.activeElement;
  paletteInput.value = '';
  selectedIndex = 0;
  renderResults();
  if (!paletteDialog.open) openDialog(paletteDialog, previousFocus);
  paletteInput.focus();
}

function closePalette() {
  if (paletteDialog?.open) closeDialog(paletteDialog);
  else previousFocus?.focus?.();
  previousFocus = null;
}

export function initPalette() {
  document.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      openPalette();
    }
  });
  document.addEventListener('localechange', () => {
    if (!paletteDialog) return;
    // FE-104: the focus test ran *after* the dialog was removed, so
    // document.activeElement was already <body> and the open palette was simply
    // discarded. Decide first, then rebuild, and keep the original focus target.
    const wasOpen = paletteDialog.open;
    const hadFocus = paletteDialog.contains(document.activeElement);
    const restoreTo = previousFocus;
    paletteDialog.remove();
    paletteDialog = null;
    paletteInput = null;
    paletteResults = null;
    resultRows = [];
    resultsRequest += 1;
    if (!wasOpen && !hadFocus) return;
    openPalette();
    previousFocus = restoreTo;
  });
}

export { ACTIONS };
