import { subscribe } from './events.js';
import { formatMoney, cycleFilterState, integerScale, facetCounts } from './pure.js';
import { renderCoverModel, bindCoverModel } from './model3d.js';
import { openDetailsPopup } from './details.js';
import { $, escapeHtml, duration, fact, gameLinks, RATIO_BUCKETS, RATIO_REP, coverBucketOf, artworkKinds, trigramsOf, expandTrigrams, apiPath } from './util.js';
import { token, AppState, gameIdOf, selectedIds, media, coverSource, badgeVisibility, renderBadges, api, nativePickFolder, nativePickFile, nativeReveal, notify, showToast, setButtonBusy, waitForJob, ensureProfiles, applyLocaleStrings, applySidebarVisibility, platformCategoryFor, filteredGames, warmSearchIndex, loadExplorerFacets, scheduleSearch, resetQuery, invalidateFilterCache } from './state.js';
import { loadTheme, deletePlaylist, openProfiles } from './settings.js';
import { importFolder, importDroppedFolder } from './imports.js';
import { openGameDialog, convertShelfEntry, confirmAction, promptInput, promptChoice, openDialog, closeDialog } from './dialogs.js';
import { syncHash } from './router.js';
import { openMetadata, steamMetadata, loadAchievements, renderAchievementTabs } from './metadata.js';
import { captureScreenshot, downloadBezel } from './media.js';
import { launch, openSessions, backupSaves, discoverSaves, loadBackups, openSaveHistory } from './sessions.js';
import {
  resolveDiscoveryContinueIds,
  selectContinueShelf,
  shouldShowDesktopContinueShelf,
  isResumeCheckpointReady,
  isBookmarkSnapshotLoadable,
  isBookmarkOlderThanLatest,
  momentScreenshotIndex,
  formatShortShelfDate,
} from './continue_shelf.js';
import { renderVaultSummaryBadge } from './savevault.js';
import { openSealCapsuleDialog } from './playerlog.js';
import { watchSteamAppFromGame } from './deals.js';
import { installGameyfin, uninstallGameyfin, ludusaviAction, hoardAction } from './storefront.js';
import { openReader } from './reader.js';
import { applyMoodForGame, clearMood } from './mood.js';
import { t, getLocale } from './i18n.js';
import { mountMomentsPanel, mountResumeAffordance } from './moments.js';
import { openSetupCenter, setupDismissedPersisted } from './setup.js';
import { initDnaSearch, dnaMoreLikeThis, dnaSearchMode } from './dna.js';

const DETAILS_WIDTH_KEY = 'openbox-details-width';
// Folder grants made in this session, by game id. They let the Launch Doctor offer Remove access.
const grantedAccess = new Map();
// FE-63: ticket for the async platform details pane; only the newest call paints.
let platformDetailsGen = 0;
// FE-69: bumped whenever the platform video changes so the <video> URL bypasses
// the browser's cached response for the previous file.
let platformVideoEpoch = 0;
// FE-67: ticket for the per-game high score table fetch; only the newest paints.
let highscoreGen = 0;

// Story reuses the History → Timeline markup (timeline-group/entry/meta) so
// the per-game narrative needs no new styles or design tokens.
const STORY_KIND_LABELS = {added: 'Added', first_played: 'First played', session: 'Session', milestone: 'Milestone', progress: 'Progress', moment: 'Moment'};
// Story day grouping: event timestamps arrive in two flavors — UTC-aware
// ISO strings (moments) and naive-local ISO strings (sessions). Group by the
// viewer's LOCAL calendar day: `new Date()` converts aware values to local
// and parses naive values as local (the existing convention), so reading the
// local Y/M/D components below groups a 23:30 local moment with its session
// instead of under the following UTC date.
function localDayKey(isoString) {
  const text = String(isoString || '').trim();
  if (!text) return 'Unknown date';
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return 'Unknown date';
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}
const STORY_EXPORT_WIDTH = 900;
const STORY_ROW_HEIGHT = 44;
const STORY_HEADER_HEIGHT = 128;
const STORY_PAD = 32;
const STORY_FONT = '"Segoe UI", system-ui, -apple-system, sans-serif';
// Colours mirror the light palette tokens in static/app.css. The export is a
// standalone PNG the user keeps or shares, so it cannot inherit theme tokens.
const STORY_INK = '#1a1614';
const STORY_MUTED = '#6b6259';
const STORY_RULE = '#d8d0c6';
const STORY_BG = '#fbf7f2';
const STORY_ACCENT = '#FF7A1A';

// Export the already-fetched story as a PNG (1.15). This is deliberately
// client-side: the server already returns every field the card needs, so a PNG
// is a render of data in hand rather than a new endpoint or a dependency. A
// pure-Python image encoder was rejected in 1.12 for good reason; the browser
// canvas is already here.
function exportStoryPng(story) {
  const events = (story && story.events) || [];
  const totals = (story && story.totals) || {};
  const name = (story && story.name) || 'Story';
  const groups = {};
  events.forEach(event => {
    const day = localDayKey(event.at);
    if (!groups[day]) groups[day] = [];
    groups[day].push(event);
  });
  const days = Object.keys(groups).sort();
  const rows = days.reduce((total, day) => total + 1 + groups[day].length, 0);
  const height = Math.max(
    STORY_HEADER_HEIGHT,
    STORY_HEADER_HEIGHT + rows * STORY_ROW_HEIGHT + STORY_PAD
  );

  const canvas = document.createElement('canvas');
  canvas.width = STORY_EXPORT_WIDTH;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  if (!ctx) return null;

  ctx.fillStyle = STORY_BG;
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = STORY_ACCENT;
  ctx.fillRect(0, 0, canvas.width, 6);

  ctx.fillStyle = STORY_INK;
  ctx.font = `700 30px ${STORY_FONT}`;
  ctx.textBaseline = 'top';
  ctx.fillText(name, STORY_PAD, 28);
  ctx.fillStyle = STORY_MUTED;
  const summary = `${totals.sessions || 0} sessions · ${duration(totals.playtime_seconds || 0)}${totals.progress ? ` · ${totals.progress}` : ''}`;
  ctx.fillText(summary, STORY_PAD, 70);

  ctx.strokeStyle = STORY_RULE;
  ctx.beginPath();
  ctx.moveTo(STORY_PAD, 104.5);
  ctx.lineTo(canvas.width - STORY_PAD, 104.5);
  ctx.stroke();

  let y = STORY_HEADER_HEIGHT;
  days.forEach(day => {
    ctx.fillStyle = STORY_ACCENT;
    ctx.font = `700 15px ${STORY_FONT}`;
    ctx.fillText(day, STORY_PAD, y);
    y += 22;
    groups[day].forEach(event => {
      ctx.fillStyle = STORY_INK;
      ctx.font = `400 16px ${STORY_FONT}`;
      ctx.fillText(String(event.title || ''), STORY_PAD + 12, y);
      const meta = [STORY_KIND_LABELS[event.kind] || event.kind || '', event.detail || '']
        .filter(Boolean).join(' · ');
      if (meta) {
        ctx.fillStyle = STORY_MUTED;
        ctx.font = `400 13px ${STORY_FONT}`;
        ctx.textAlign = 'right';
        ctx.fillText(meta, canvas.width - STORY_PAD, y + 3);
        ctx.textAlign = 'left';
      }
      y += STORY_ROW_HEIGHT;
    });
  });
  return canvas;
}

function downloadStoryPng(story) {
  const canvas = exportStoryPng(story);
  if (!canvas) return false;
  const link = document.createElement('a');
  const slug = String((story && story.name) || 'story')
    .toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'story';
  link.download = `openbox-story-${slug}.png`;
  link.href = canvas.toDataURL('image/png');
  document.body.appendChild(link);
  link.click();
  link.remove();
  return true;
}
async function mountStoryPanel(game, container) {
  if (!container || !game) return;
  container.innerHTML = '<p class="description">Loading story…</p>';
  try {
    const story = await api(`/api/v2/story?game_id=${encodeURIComponent(game.game_id || '')}&id=${encodeURIComponent(game.id)}`);
    const events = story.events || [];
    const totals = story.totals || {};
    const groups = {};
    events.forEach(event => {
      const day = localDayKey(event.at);
      if (!groups[day]) groups[day] = [];
      groups[day].push(event);
    });
    const days = Object.keys(groups).sort();
    container.innerHTML = `<div class="detail-card"><div class="dialog-head"><h3>${escapeHtml(story.name || game.name || 'Story')}</h3><button type="button" class="icon-button" data-story-png aria-label="Export story as PNG">PNG</button></div><p class="description">${totals.sessions || 0} sessions · ${escapeHtml(duration(totals.playtime_seconds || 0))}${totals.progress ? ` · ${escapeHtml(totals.progress)}` : ''}</p>${days.length ? days.map(day => `<div class="timeline-group"><h3 class="timeline-date">${escapeHtml(day)}</h3>${groups[day].map(event => `<div class="timeline-entry"><div class="timeline-meta"><div class="timeline-name">${escapeHtml(event.title || '')}</div><div class="timeline-duration">${escapeHtml(STORY_KIND_LABELS[event.kind] || event.kind || '')}${event.detail ? ` · ${escapeHtml(event.detail)}` : ''}</div></div></div>`).join('')}</div>`).join('') : '<p class="description">No recorded history for this game yet.</p>'}</div>`;
    const exportButton = container.querySelector('[data-story-png]');
    if (exportButton) {
      exportButton.setAttribute('aria-label', t('story.export_png'));
      exportButton.onclick = () => downloadStoryPng(story);
    }
  } catch (error) {
    container.innerHTML = `<p class="description">${escapeHtml(error.message || 'Story unavailable.')}</p>`;
  }
}
const DETAILS_COLLAPSED_KEY = 'openbox-details-collapsed';
const VIRTUAL_GRID_KEY = 'openbox-virtual-grid';
let lastFacetsFingerprint = null;
let detailsDragActive = false;
let detailSheetScrollTop = 0;
let smartQueryRequest = 0;

async function refreshSmartQuery(query) {
  const text = String(query || '').trim();
  const request = ++smartQueryRequest;
  if (!text) {
    AppState.queryParse = null;
    AppState.queryParseText = '';
    AppState.queryMatchIds = null;
    AppState.queryMatchTotal = null;
    AppState.queryMatchTruncated = false;
    invalidateFilterCache();
    return;
  }
  try {
    const result = await api('/api/v2/library/query/parse', {
      method: 'POST',
      body: JSON.stringify({query: text}),
    });
    if (request !== smartQueryRequest) return;
    AppState.queryParse = result;
    AppState.queryParseText = text;
    const ids = (result.matched_game_ids || []).map(String);
    AppState.queryMatchIds = new Set(ids);
    // F10: the server caps the identifier payload at 20,000 and returns the true
    // `match_count` beside it. Nothing read that number, so a query matching
    // 20,001 games silently dropped one and the grid showed a plausible-looking
    // result set with no way to tell it was incomplete.
    AppState.queryMatchTotal = Number.isFinite(Number(result.match_count)) ? Number(result.match_count) : ids.length;
    AppState.queryMatchTruncated = AppState.queryMatchTotal > ids.length;
  } catch {
    if (request !== smartQueryRequest) return;
    // The local matcher still keeps search usable if the interpretation
    // preview is temporarily unavailable.
    AppState.queryParse = null;
    AppState.queryParseText = '';
    AppState.queryMatchIds = null;
    AppState.queryMatchTotal = null;
    AppState.queryMatchTruncated = false;
  }
  invalidateFilterCache();
  renderQueryChips();
  renderGrid();
}

// Virtual grid feature flag: localStorage['openbox-virtual-grid'] !== '0' enables windowing.
// When disabled, grid renders all items without spacers or IntersectionObserver.
function isVirtualEnabled() {
  try { return localStorage.getItem(VIRTUAL_GRID_KEY) !== '0'; } catch { return true; }
}

// Trigram Worker: offload trigram expansion/search when Worker is available, fallback to main thread otherwise.
// Shared trigram logic lives in util.js (trigramsOf/expandTrigrams) and worker.search.js for parity.
let _searchWorker = null;
let _workerSeq = 0;
const _workerPending = new Map();
function getSearchWorker() {
  if (_searchWorker) return _searchWorker;
  try {
    if (typeof Worker !== 'function') return null;
    const w = new Worker('./static/worker.search.js');
    w.onmessage = e => {
      const data = e.data || {};
      if (data.type === 'facets') { applyFacetCounts(data); return; }
      const pending = _workerPending.get(data.id);
      if (pending) {
        _workerPending.delete(data.id);
        if (data.error) pending.reject(new Error(data.error));
        else pending.resolve(data);
      }
    };
    w.onerror = e => {
      // Worker failed: clear pending with fallback
      for (const [, pending] of _workerPending) pending.reject(new Error(e.message || 'Worker error'));
      _workerPending.clear();
      setFacetBusy(false);
    };
    _searchWorker = w;
    return w;
  } catch { return null; }
}
// FE-97: the worker receives a structured clone of `games`, so its own
// `games === games` cache check could never hold and it rebuilt the full term
// index on every keystroke. `_refreshCounter` already versions the library on the
// UI thread; it travels with the payload as the worker's cache key.
function libraryRefresh() {
  return Number(AppState._refreshCounter) || 0;
}
function workerSearch(query, games) {
  const w = getSearchWorker();
  if (!w) return null;
  const id = String(++_workerSeq);
  return new Promise((resolve, reject) => {
    _workerPending.set(id, { resolve, reject });
    try { w.postMessage({ id, type: 'search', query, games, refresh: libraryRefresh() }); } catch (err) { _workerPending.delete(id); reject(err); }
    // fallback timeout: if worker doesn't respond in 200ms, reject to fallback
    setTimeout(() => {
      if (_workerPending.has(id)) { _workerPending.delete(id); reject(new Error('Worker timeout')); }
    }, 200);
  });
}
// FE-97: `alternate_names` is an array in some payloads and a single string in
// others; the `Array.isArray(x) ? x : []` spread silently dropped the string form.
function alternateNamesOf(game) {
  const raw = game && game.alternate_names;
  if (Array.isArray(raw)) return raw.filter(Boolean);
  return raw === undefined || raw === null || raw === '' ? [] : [raw];
}
// The UI-thread scan, kept as its own function so `verifyWorkerParity()` has a
// real reference implementation to compare the worker against.
function mainThreadSearch(query, games) {
  // Identical logic to worker.search.js searchGames
  const q = String(query || '').trim().toLowerCase();
  if (!q) return games.slice();
  const qTrigrams = trigramsOf(q);
  return games.filter(game => {
    const hay = [game.name, game.sort_title, ...alternateNamesOf(game)].filter(Boolean).join(' ').toLowerCase();
    if (hay.includes(q)) return true;
    if (qTrigrams.size >= 3) {
      const hayTri = trigramsOf(hay);
      let common = 0;
      for (const t of qTrigrams) if (hayTri.has(t)) common++;
      if (common / qTrigrams.size >= 0.5) return true;
    }
    if (q.length >= 2 && q.length <= 8 && /^[a-z0-9]+$/i.test(q)) {
      const words = String(game.name || '').trim().match(/[A-Za-z0-9]+/g) || [];
      const acronym = words.map(w => w[0].toLowerCase()).join('');
      if (acronym === q || acronym.includes(q)) return true;
      if (words.length > 1 && ['the', 'a', 'an'].includes(words[0].toLowerCase())) {
        const sub = words.slice(1).map(w => w[0].toLowerCase()).join('');
        if (sub === q || sub.includes(q)) return true;
      }
    }
    return false;
  });
}
async function searchWithFallback(query, games) {
  // Try worker first, fallback to main-thread advancedQueryMatches + trigramScore
  try {
    const res = await workerSearch(query, games);
    if (res && Array.isArray(res.results)) return res.results;
  } catch { /* fallback */ }
  return mainThreadSearch(query, games);
}
// Facet counts for the filter chips. Counting every game on the UI thread
// costs a long task on each render, so the counts come from the search
// worker. The generation number discards a reply that a newer request has
// already superseded.
let _facetGeneration = 0;
let _facetCounts = null;
let _facetGamesRef = null;
let _facetCategoriesRef = null;

function facetCountsForRender() {
  // Worker counts while they are current; the same helper on the UI thread
  // when no worker answered or none could start.
  if (_facetCounts) return _facetCounts;
  return facetCounts(AppState.games, AppState.appSettings.platform_categories || {});
}

function setFacetBusy(busy) {
  [$('platforms'), $('platformCategories')].forEach(element => {
    if (!element) return;
    element.classList.toggle('is-busy', Boolean(busy));
    element.setAttribute('aria-busy', busy ? 'true' : 'false');
  });
}

function requestFacetCounts() {
  const games = AppState.games;
  const categories = AppState.appSettings.platform_categories || {};
  if (_facetCounts && games === _facetGamesRef && categories === _facetCategoriesRef) return;
  const worker = getSearchWorker();
  if (!worker) {
    // No worker: the counts come from the UI thread, as they always did.
    _facetCounts = facetCounts(games, categories);
    _facetGamesRef = games;
    _facetCategoriesRef = categories;
    return;
  }
  const generation = ++_facetGeneration;
  _facetGamesRef = games;
  _facetCategoriesRef = categories;
  setFacetBusy(true);
  try {
    // Only the platform values travel: the worker counts them, and cloning
    // 20,000 game records would cost more than the counting it replaces.
    const platforms = games.map(game => game?.platform);
    worker.postMessage({
      id: String(++_workerSeq),
      type: 'facets',
      query: ($('sidebarSearch')?.value || '').trim(),
      generation,
      platforms,
      platform_categories: categories,
    });
  } catch {
    _facetCounts = facetCounts(games, categories);
    setFacetBusy(false);
  }
}

function applyFacetCounts(data) {
  // A reply for an older generation is stale: a newer request is in flight.
  if (!data || data.generation !== _facetGeneration) return;
  if (data.error || !data.counts) {
    // FE-97: an error reply left `aria-busy="true"` on the filter chips for the
    // rest of the session. Count on the UI thread and retire the spinner.
    _facetCounts = facetCounts(AppState.games, AppState.appSettings.platform_categories || {});
    setFacetBusy(false);
    return;
  }
  _facetCounts = data.counts;
  setFacetBusy(false);
  renderPlatforms();
  renderPlatformCategories();
}

// Expose for testing that worker and main produce identical results (F1 acceptance)
async function verifyWorkerParity(query, games) {
  // FE-97: this called `searchWithFallback()`, which prefers the worker — so the
  // "main thread" side of the comparison was the worker again and the check could
  // never fail. Compare against the real scan.
  const main = mainThreadSearch(query, games);
  try {
    const w = getSearchWorker();
    if (!w) return { parity: true, reason: 'no-worker-fallback' };
    const id = String(++_workerSeq);
    const workerRes = await new Promise((resolve, reject) => {
      _workerPending.set(id, { resolve, reject });
      w.postMessage({ id, type: 'search', query, games, refresh: libraryRefresh() });
      setTimeout(() => { if (_workerPending.has(id)) { _workerPending.delete(id); reject(new Error('timeout')); } }, 500);
    });
    const wResults = workerRes.results || [];
    const same = main.length === wResults.length && main.every((g, i) => g.id === wResults[i].id);
    return { parity: same, main: main.length, worker: wResults.length };
  } catch (e) { return { parity: false, error: String(e.message || e) }; }
}

// IntersectionObserver for virtual spacer windowing
let _virtualObserver = null;
// The pane scrolls more than the grid: the library head, the Jump back in
// hero, and the drop zone sit above it; Play insights follows the grid.
// Virtual-window math works in grid-relative space, so convert pane.scrollTop
// by the grid's offset inside the pane.
function gridTopInPane() {
  const pane = document.querySelector('main.library');
  const grid = $('grid');
  if (!pane || !grid) return 0;
  return grid.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop;
}
function ensureVirtualObserver() {
  if (!isVirtualEnabled()) return;
  if (typeof IntersectionObserver === 'undefined') return;
  const pane = document.querySelector('main.library');
  if (!pane) return;
  if (_virtualObserver) _virtualObserver.disconnect();
  _virtualObserver = new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (entry.isIntersecting && entry.intersectionRatio > 0) {
        // Spacer became visible: expand window by rendering with updated scroll
        const top = Math.max(0, pane.scrollTop - gridTopInPane());
        if (gridRowHeight && Math.abs(top - gridScrollTop) < 1) return;
        gridScrollTop = top;
        renderGrid({ fromScroll: true });
      }
    }
  }, { root: pane, threshold: 0, rootMargin: '400px' });
  // Observe current spacers after next render
  requestAnimationFrame(() => {
    const spacers = document.querySelectorAll('#grid .grid-spacer');
    spacers.forEach(el => _virtualObserver.observe(el));
  });
}

function leaveActivePreset() {
  if (AppState.activeFilterPreset) AppState.activeFilterPreset = '';
}
function ensureSmartFilterRules() {
  if (!AppState.smartFilterRules) AppState.smartFilterRules = {};
  return AppState.smartFilterRules;
}
function visibleGames() {
  return filteredGames();
}
function openManualReader(game) {
  if (!game?.has_manual) return;
  openReader({...game, documents: [{name: 'Manual', path: game.manual || 'manual'}]}, 0, media(game, 'manual'));
}
function currentPresetRules() {
  const preset = AppState.filterPresets.find(item => item.name === AppState.activeFilterPreset);
  return preset?.rules || {};
}
function effectiveQueryState() {
  const presetRules = currentPresetRules();
  return {
    view: presetRules.view || $('view')?.value || 'all',
    platform: presetRules.platform || AppState.platform,
    platformCategory: presetRules.platform_category || AppState.platformCategory,
    esrb: presetRules.esrb || $('esrbFilter')?.value || '',
    query: (presetRules.query || $('sidebarSearch')?.value || '').trim(),
    playlist: AppState.activePlaylist,
    preset: AppState.activeFilterPreset,
    explorer: {...AppState.explorerRules},
    importBatchId: AppState.importBatchId,
    smart: {...(AppState.smartFilterRules || {})},
    exclude: {...(AppState.filterExclusions || {})},
    presetExclude: {...(presetRules.exclude || {})},
  };
}
function setFilterExclusions(field, values) {
  if (values && values.length) AppState.filterExclusions[field] = values;
  else delete AppState.filterExclusions[field];
  invalidateFilterCache();
}
function cycleSingleFilter(field, value) {
  const stateKey = field === 'platform' ? 'platform' : 'platformCategory';
  const current = AppState[stateKey] || 'all';
  const result = cycleFilterState(field, value, {
    include: current !== 'all' && current === value ? [value] : [],
    exclude: [...(AppState.filterExclusions[field] || [])],
  });
  AppState[stateKey] = result.include[0] || 'all';
  setFilterExclusions(field, result.exclude);
}
function smartFilterValue(key) {
  return AppState.smartFilterRules?.[key];
}
function cycleSmartFilter(key, value) {
  const exclusions = [...(AppState.filterExclusions[key] || [])];
  if (smartFilterValue(key) === value) {
    delete AppState.smartFilterRules[key];
    if (!exclusions.includes(value)) exclusions.push(value);
  } else if (exclusions.includes(value)) {
    exclusions.splice(exclusions.indexOf(value), 1);
  } else {
    AppState.smartFilterRules[key] = value;
  }
  AppState.filterExclusions ||= {};
  setFilterExclusions(key, exclusions);
}
function smartFilterExcluded(key, value) {
  return (AppState.filterExclusions[key] || []).includes(value);
}
function filterValueLabel(value) {
  if (value === true) return 'Yes';
  if (value === false) return 'No';
  if (value && typeof value === 'object') {
    return Array.isArray(value.values) ? `${value.op}: ${value.values.join(', ')}` : JSON.stringify(value);
  }
  return String(value);
}
function renderSourceFilter() {
  const select = $('sourceFilter');
  if (!select) return;
  const sources = [...new Set(AppState.games.map(game => game.source).filter(Boolean))].sort();
  const current = select.value;
  select.innerHTML = `<option value="">Any source</option>${sources.map(source => `<option value="${escapeHtml(source)}">${escapeHtml(source)}</option>`).join('')}`;
  select.value = sources.includes(current) ? current : '';
  const checkbox = $('sourceExclude');
  if (checkbox) {
    checkbox.disabled = !select.value;
    checkbox.checked = Boolean(select.value && (AppState.filterExclusions.source || []).includes(select.value));
  }
}
function bindSourceFilter() {
  const select = $('sourceFilter');
  const checkbox = $('sourceExclude');
  if (!select || select.dataset.bound) return;
  select.dataset.bound = '1';
  const sync = () => {
    leaveActivePreset();
    const values = [...(AppState.filterExclusions.source || [])].filter(value => value !== (select.dataset.previousSource || ''));
    if (select.value && checkbox?.checked) values.push(select.value);
    setFilterExclusions('source', values);
    select.dataset.previousSource = select.value;
    render();
    loadTheme();
  };
  select.onchange = sync;
  if (checkbox) checkbox.onchange = sync;
}
function renderFilterButtonTooltip() {
  const button = $('filterDrawerButton');
  if (!button) return;
  const state = effectiveQueryState();
  const included = [];
  const excluded = [];
  if (state.preset) included.push(`Preset: ${state.preset}`);
  if (state.playlist) included.push(`Playlist: ${state.playlist}`);
  if (state.platform !== 'all') included.push(`Platform: ${state.platform}`);
  if (state.platformCategory !== 'all') included.push(`Category: ${state.platformCategory}`);
  if (state.view !== 'all') included.push(`View: ${$('view')?.selectedOptions[0]?.text || state.view}`);
  if (state.esrb) included.push(`ESRB: ${state.esrb}`);
  if (state.query) included.push(`Search: ${state.query}`);
  const selectedSource = $('sourceFilter')?.value || '';
  const excludedSourceNames = new Set((Array.isArray(state.exclude.source) ? state.exclude.source : [state.exclude.source]).filter(Boolean).map(value => String(value).toLowerCase()));
  if (selectedSource && !excludedSourceNames.has(selectedSource.toLowerCase())) included.push(`Source: ${selectedSource}`);
  Object.entries(state.smart).forEach(([field, value]) => included.push(`${field}: ${filterValueLabel(value)}`));
  Object.entries(state.exclude).forEach(([field, values]) => {
    (Array.isArray(values) ? values : [values]).forEach(value => excluded.push(`${field}: ${filterValueLabel(value)}`));
  });
  Object.entries(state.presetExclude).forEach(([field, values]) => {
    (Array.isArray(values) ? values : [values]).forEach(value => excluded.push(`${field}: ${filterValueLabel(value)}`));
  });
  const text = included.length || excluded.length
    ? `Active: ${included.join(', ') || 'none'}; Excluded: ${excluded.join(', ') || 'none'}`
    : 'No active filters';
  button.title = text;
  button.setAttribute('aria-label', text);
}
function detailsHasContent() {
  if (document.body.classList.contains('details-popup')) return true;
  if (AppState.selectedId !== null && AppState.games.some(item => item.id === AppState.selectedId)) return true;
  return AppState.platform !== 'all' || AppState.platformCategory !== 'all' || Boolean(AppState.activePlaylist);
}
function applyDetailsLayout() {
  const workspace = document.querySelector('.workspace');
  const details = $('details');
  if (!workspace || !details) return;
  const narrow = window.matchMedia('(max-width:760px)').matches;
  const hasContent = detailsHasContent();
  const collapsed = !hasContent || localStorage.getItem(DETAILS_COLLAPSED_KEY) === '1';
  const width = Math.min(640, Math.max(280, Number(localStorage.getItem(DETAILS_WIDTH_KEY)) || 410));
  details.classList.toggle('details-collapsed', collapsed && !narrow);
  if (narrow) {
    workspace.style.gridTemplateColumns = '';
    details.style.width = '';
    details.classList.toggle('detail-sheet-open', AppState.selectedId !== null);
    if (AppState.selectedId !== null) {
      details.style.position = 'fixed';
      details.style.left = '0';
      details.style.right = '0';
      details.style.bottom = '0';
      details.style.maxHeight = '72vh';
      details.style.zIndex = '8';
      details.style.borderTop = '1px solid var(--line)';
    } else {
      details.style.position = '';
      details.style.left = '';
      details.style.right = '';
      details.style.bottom = '';
      details.style.maxHeight = '';
      details.style.zIndex = '';
      details.style.borderTop = '';
    }
    return;
  }
  details.classList.remove('detail-sheet-open');
  details.style.position = '';
  details.style.left = '';
  details.style.right = '';
  details.style.bottom = '';
  details.style.maxHeight = '';
  details.style.zIndex = '';
  details.style.borderTop = '';
  if (collapsed) {
    workspace.style.gridTemplateColumns = '190px minmax(520px,1fr) 0';
    details.style.width = '0';
    details.style.overflow = 'hidden';
  } else {
    workspace.style.gridTemplateColumns = `190px minmax(520px,1fr) ${width}px`;
    details.style.width = `${width}px`;
    details.style.overflow = '';
  }
}
let detailsResizeDocBound = false;
function bindDetailsResize() {
  const handle = $('detailsResizeHandle');
  if (!handle || handle.dataset.bound) return;
  handle.dataset.bound = '1';
  const onMove = event => {
    if (!detailsDragActive) return;
    const workspace = document.querySelector('.workspace');
    if (!workspace) return;
    const width = Math.min(640, Math.max(280, workspace.getBoundingClientRect().right - event.clientX));
    localStorage.setItem(DETAILS_WIDTH_KEY, String(width));
    applyDetailsLayout();
  };
  const stopDrag = () => {
    if (!detailsDragActive) return;
    detailsDragActive = false;
    document.body.style.userSelect = '';
  };
  handle.addEventListener('mousedown', event => {
    if (window.matchMedia('(max-width:760px)').matches) return;
    detailsDragActive = true;
    document.body.style.userSelect = 'none';
    event.preventDefault();
  });
  handle.addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const delta = event.key === 'ArrowLeft' ? 24 : -24;
    const width = Math.min(640, Math.max(280, Number(localStorage.getItem(DETAILS_WIDTH_KEY) || 410) + delta));
    localStorage.setItem(DETAILS_WIDTH_KEY, String(width));
    applyDetailsLayout();
  });
  if (!detailsResizeDocBound) {
    detailsResizeDocBound = true;
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', stopDrag);
  }
  handle.addEventListener('dblclick', () => {
    const collapsed = localStorage.getItem(DETAILS_COLLAPSED_KEY) === '1';
    localStorage.setItem(DETAILS_COLLAPSED_KEY, collapsed ? '0' : '1');
    applyDetailsLayout();
  });
}
function bindFilterDrawer() {
  const drawer = $('filterDrawer');
  const body = $('filterDrawerBody');
  const openBtn = $('filterDrawerButton');
  if (!drawer || !body || body.dataset.bound) return;
  body.dataset.bound = '1';
  const smartButtons = [
    ['favorite', 'Favorites', true],
    ['installed', 'Installed', 'installed'],
    ['progress', 'In progress', 'Playing'],
    ['has_saves', 'Has saves', true],
    ['has_achievements', 'Achievements', true],
    ['has_missing_media', 'Missing media', true],
    ['has_highscores', 'High scores', true],
  ];
  const smartLabel = (key, value) => {
    if (smartFilterValue(key) === value) return 'active is-included';
    if (smartFilterExcluded(key, value)) return 'is-excluded';
    return '';
  };
  const paintSmartButtons = () => {
    body.querySelectorAll('[data-smart-filter]').forEach(button => {
      const value = button.dataset.smartValue === 'true' ? true : button.dataset.smartValue;
      button.className = `platform ${smartLabel(button.dataset.smartFilter, value)}`.trim();
      button.setAttribute('aria-pressed', button.classList.contains('is-excluded') ? 'mixed' : button.classList.contains('is-included') ? 'true' : 'false');
    });
  };
  const achievementSources = new Map([['retroachievements', 'RetroAchievements'], ['steam', 'Steam']]);
  for (const game of AppState.games || []) {
    for (const [key, source] of Object.entries(game.achievement_sources || {})) {
      achievementSources.set(key, source?.name || key);
    }
  }
  body.innerHTML = `<div class="platforms smart-filter-grid">${smartButtons.map(([key, label, value]) => `<button type="button" class="platform" data-smart-filter="${key}" data-smart-value="${value === true ? 'true' : escapeHtml(value)}">${escapeHtml(label)}</button>`).join('')}</div>
    <div class="smart-filter-text-rule">
      <label class="field"><span>Achievements source</span><select id="smartAchievementSource"><option value="">Any source</option>${[...achievementSources].map(([key, label]) => `<option value="${escapeHtml(key)}">${escapeHtml(label)}</option>`).join('')}</select></label>
      <label class="check"><input type="checkbox" id="smartAchievementSourceExclude"> Exclude this source</label>
      <button type="button" class="icon-button" id="applyAchievementSource">Apply source</button>
    </div>
    <div class="smart-filter-text-rule">
      <label class="field"><span>Text field rule</span><select id="smartFilterTextField"><option value="genre">Genre</option><option value="developer">Developer</option><option value="publisher">Publisher</option><option value="region">Region</option></select></label>
      <label class="field"><span>Comparison</span><select id="smartFilterTextOp"><option value="contains_any">contains any</option><option value="not_contains_any">does not contain any</option></select></label>
      <label class="field"><span>Values, comma separated</span><input id="smartFilterTextValues" type="search" placeholder="Action, RPG"></label>
    </div>
    <label class="field"><span>Developer contains</span><input id="smartFilterDeveloper" type="search" placeholder="Developer"></label>
    <label class="field"><span>Publisher contains</span><input id="smartFilterPublisher" type="search" placeholder="Publisher"></label>
    <details class="advanced-search-help"><summary>Advanced search help</summary><p class="description">Use typed tokens in search: <code>developer:"Name"</code>, <code>publisher:"Name"</code>, <code>favorite:yes</code>, <code>installed:yes</code>, <code>progress:Playing</code>, <code>import_batch_id:"id"</code>. Prefix with <code>-</code> to exclude. Click a filter once to include it, again to exclude it, and again to clear it.</p></details>`;
  paintSmartButtons();
  const sourceRule = AppState.smartFilterRules?.achievements_source;
  const currentSource = Array.isArray(sourceRule) ? sourceRule[0] : sourceRule;
  if (currentSource && achievementSources.has(currentSource)) {
    $('smartAchievementSource').value = currentSource;
    $('smartAchievementSourceExclude').checked = (AppState.filterExclusions?.achievements_source || []).includes(currentSource);
  }
  $('applyAchievementSource').onclick = () => {
    const source = $('smartAchievementSource').value;
    leaveActivePreset();
    delete AppState.smartFilterRules.achievements_source;
    const exclusions = [...(AppState.filterExclusions?.achievements_source || [])];
    const index = exclusions.indexOf(source);
    if (!source) {
      setFilterExclusions('achievements_source', []);
    } else if ($('smartAchievementSourceExclude').checked) {
      if (index < 0) exclusions.push(source);
      setFilterExclusions('achievements_source', exclusions);
    } else {
      if (index >= 0) exclusions.splice(index, 1);
      setFilterExclusions('achievements_source', exclusions);
      AppState.smartFilterRules.achievements_source = source;
    }
    invalidateFilterCache();
    render();
  };
  body.querySelectorAll('[data-smart-filter]').forEach(button => {
    button.onclick = () => {
      leaveActivePreset();
      const value = button.dataset.smartValue === 'true' ? true : button.dataset.smartValue;
      cycleSmartFilter(button.dataset.smartFilter, value);
      paintSmartButtons();
      render();
    };
  });
  $('applySmartFilters').onclick = () => {
    leaveActivePreset();
    const dev = $('smartFilterDeveloper')?.value.trim();
    const pub = $('smartFilterPublisher')?.value.trim();
    const field = $('smartFilterTextField')?.value;
    const op = $('smartFilterTextOp')?.value;
    const values = ($('smartFilterTextValues')?.value || '').split(',').map(value => value.trim()).filter(Boolean);
    if (values.length && field) AppState.smartFilterRules[field] = {op, values};
    const parts = [];
    if (dev) parts.push(`developer:"${dev.replace(/"/g, '')}"`);
    if (pub) parts.push(`publisher:"${pub.replace(/"/g, '')}"`);
    if (parts.length) $('sidebarSearch').value = parts.join(' ');
    invalidateFilterCache();
    drawer.close();
    render();
  };
  if (openBtn) openBtn.onclick = () => drawer.showModal();
  if ($('closeFilterDrawer')) $('closeFilterDrawer').onclick = () => drawer.close();
}
function liveFilterRules() {
  const rules = {
    platform: AppState.platform,
    platform_category: AppState.platformCategory,
    view: $('view').value,
    query: $('sidebarSearch').value.trim(),
    esrb: $('esrbFilter')?.value || '',
    progress: AppState.explorerRules.progress || ($('view').value === 'playing' ? 'Playing' : ''),
    ...AppState.smartFilterRules,
  };
  const source = $('sourceFilter')?.value || '';
  const excludedSources = new Set((AppState.filterExclusions?.source || []).map(value => String(value).toLowerCase()));
  if (source && !excludedSources.has(source.toLowerCase())) rules.source = source;
  if (Object.keys(AppState.filterExclusions || {}).length) rules.exclude = {...AppState.filterExclusions};
  return rules;
}
async function updateActivePreset() {
  const name = AppState.activeFilterPreset;
  if (!name) return;
  const preset = AppState.filterPresets.find(item => item.name === name);
  const rules = liveFilterRules();
  try {
    await api('/api/filter-presets', {method: 'POST', body: JSON.stringify({name, rules, bigbox_quick: preset?.bigbox_quick || false})});
    await refresh();
    notify(t('notify.library.preset_updated'));
  } catch (error) { notify(error.message); }
}
function renderQueryChips() {
  const container = $('queryChips');
  if (!container) return;
  const state = effectiveQueryState();
  const chips = [];
  const addChip = (key, label, remove, excludeField = '') => chips.push(`<button type="button" class="platform query-chip" data-chip-remove="${escapeHtml(key)}"${excludeField ? ` data-exclude-field="${escapeHtml(excludeField)}"` : ''} aria-label="Remove ${escapeHtml(label)}">${escapeHtml(label)} ×</button>`);
  if (state.preset) addChip('preset', `Preset: ${state.preset}`, () => { AppState.activeFilterPreset = ''; });
  if (state.playlist) addChip('playlist', `Playlist: ${state.playlist}`, () => { AppState.activePlaylist = ''; });
  if (state.platform !== 'all') addChip('platform', `Platform: ${state.platform}`, () => { AppState.platform = 'all'; });
  if (state.platformCategory !== 'all') addChip('category', `Category: ${state.platformCategory}`, () => { AppState.platformCategory = 'all'; });
  if (state.view !== 'all') addChip('view', `View: ${$('view').selectedOptions[0]?.text || state.view}`, () => { $('view').value = 'all'; });
  if (state.esrb) addChip('esrb', `ESRB: ${state.esrb}`, () => { if ($('esrbFilter')) $('esrbFilter').value = ''; });
  const parsedQuery = AppState.queryParse && String(AppState.queryParseText || '').toLowerCase().trim() === state.query.toLowerCase();
  if (state.query && parsedQuery && Array.isArray(AppState.queryParse.chips) && AppState.queryParse.chips.length) {
    AppState.queryParse.chips.forEach((chip, index) => {
      const label = [chip.label, chip.display].filter(value => value !== undefined && value !== '').join(': ');
      addChip(`query:${index}`, label || 'Query filter', () => { $('sidebarSearch').value = ''; refreshSmartQuery(''); });
    });
    if (AppState.queryParse.hint) chips.push(`<span class="description query-hint">${escapeHtml(AppState.queryParse.hint)}</span>`);
  } else if (state.query) {
    addChip('search', `Search: ${state.query}`, () => { $('sidebarSearch').value = ''; refreshSmartQuery(''); });
  }
  // F10: a capped payload is only honest if it says so. This is a status line
  // rather than a removable chip -- it is not a filter the user applied, and
  // clicking it would do nothing sensible.
  if (AppState.queryMatchTruncated) {
    chips.push(`<span class="description query-hint" role="status">${escapeHtml(t('library.query_truncated', { shown: AppState.queryMatchIds?.size || 0, total: AppState.queryMatchTotal || 0 }))}</span>`);
  }
  if (state.explorer.progress) addChip('explorer', `Progress: ${state.explorer.progress === '__unset' ? t('backlog.unplayed') : state.explorer.progress}`, () => { AppState.explorerRules = {}; });
  if (state.importBatchId) addChip('import_batch', `Import batch: ${state.importBatchId}`, () => { AppState.importBatchId = ''; invalidateFilterCache(); });
  if (state.smart.has_achievements) addChip('smart_achievements', 'Achievements', () => { delete AppState.smartFilterRules.has_achievements; });
  if (state.smart.has_missing_media) addChip('smart_missing_media', 'Missing media', () => { delete AppState.smartFilterRules.has_missing_media; });
  if (state.smart.has_highscores) addChip('smart_highscores', 'High scores', () => { delete AppState.smartFilterRules.has_highscores; });
  Object.entries(state.smart).forEach(([field, value]) => {
    if (['has_achievements', 'has_missing_media', 'has_highscores'].includes(field)) return;
    addChip(`smart:${field}`, `${field}: ${filterValueLabel(value)}`, () => { delete AppState.smartFilterRules[field]; });
  });
  Object.entries(state.exclude).forEach(([field, raw]) => {
    (Array.isArray(raw) ? raw : [raw]).forEach((value, index) => {
      addChip(`exclude:${field}:${index}`, `Not ${field}: ${filterValueLabel(value)}`, null, field);
    });
  });
  Object.entries(state.presetExclude).forEach(([field, raw]) => {
    (Array.isArray(raw) ? raw : [raw]).forEach((value, index) => {
      addChip(`preset-exclude:${field}:${index}`, `Preset not ${field}: ${filterValueLabel(value)}`, null, field);
    });
  });
  const hasFilters = chips.length > 0;
  const actions = [];
  if (state.preset) actions.push('<button type="button" class="platform query-chip" id="updateActivePreset">Update preset</button>');
  if (state.query) actions.push('<button type="button" class="platform query-chip" id="saveAsCollection">Save as collection</button>');
  if (hasFilters) actions.push('<button type="button" class="platform query-chip" data-chip="clear-all">Clear all</button>');
  container.innerHTML = actions.join('') + chips.join('');
  container.querySelector('[data-chip="clear-all"]')?.addEventListener('click', () => {
    AppState.smartFilterRules = {};
    resetQuery();
    render();
  });
  if ($('updateActivePreset')) $('updateActivePreset').onclick = () => updateActivePreset();
  if ($('saveAsCollection')) $('saveAsCollection').onclick = async () => {
    const name = await promptInput({ title: 'Save as collection', label: 'Collection name', defaultValue: '' });
    if (!name) return;
    try {
      await api('/api/v2/collections', {method: 'POST', body: JSON.stringify({name, query: $('sidebarSearch').value.trim()})});
      await refresh();
      notify(t('notify.library.collection_saved', {name}));
    } catch (error) { notify(error.message); }
  };
  container.querySelectorAll('[data-chip-remove]').forEach(button => {
    button.onclick = async () => {
      const key = button.dataset.chipRemove;
      if (key.startsWith('preset-exclude:')) {
        const preset = AppState.filterPresets.find(item => item.name === AppState.activeFilterPreset);
        const [, field, index] = key.split(':');
        if (!preset) return;
        const rules = JSON.parse(JSON.stringify(preset.rules || {}));
        const rawValues = rules.exclude?.[field];
        const values = Array.isArray(rawValues) ? [...rawValues] : rawValues === undefined ? [] : [rawValues];
        values.splice(Number(index), 1);
        if (values.length) rules.exclude[field] = values;
        else delete rules.exclude[field];
        if (!Object.keys(rules.exclude || {}).length) delete rules.exclude;
        try {
          await api('/api/filter-presets', { method: 'POST', body: JSON.stringify({ name: preset.name, rules, bigbox_quick: preset.bigbox_quick || false }) });
          await refresh();
          render();
        } catch (error) { notify(error.message); }
        return;
      }
      leaveActivePreset();
      if (key === 'preset') AppState.activeFilterPreset = '';
      else if (key === 'playlist') AppState.activePlaylist = '';
      else if (key === 'platform') AppState.platform = 'all';
      else if (key === 'category') AppState.platformCategory = 'all';
      else if (key === 'view') $('view').value = 'all';
      else if (key === 'esrb' && $('esrbFilter')) $('esrbFilter').value = '';
      else if (key === 'search' || key.startsWith('query:')) { $('sidebarSearch').value = ''; refreshSmartQuery(''); }
      else if (key === 'explorer') AppState.explorerRules = {};
      else if (key === 'import_batch') { AppState.importBatchId = ''; invalidateFilterCache(); }
      else if (key === 'smart_achievements') delete AppState.smartFilterRules.has_achievements;
      else if (key === 'smart_missing_media') delete AppState.smartFilterRules.has_missing_media;
      else if (key === 'smart_highscores') delete AppState.smartFilterRules.has_highscores;
      else if (key.startsWith('smart:')) delete AppState.smartFilterRules[key.slice(6)];
      else if (key.startsWith('exclude:')) {
        const [, field, index] = key.split(':');
        const rawValues = AppState.filterExclusions[field];
        const values = Array.isArray(rawValues) ? [...rawValues] : rawValues === undefined ? [] : [rawValues];
        values.splice(Number(index), 1);
        setFilterExclusions(field, values);
      }
      render();
    };
  });
}
function markFilterAria() {
  document.querySelectorAll('#platformCategories [data-platform-category]').forEach(button => {
    const active = button.classList.contains('active');
    button.setAttribute('aria-current', active ? 'true' : 'false');
  });
  document.querySelectorAll('#platforms [data-platform]').forEach(button => {
    const active = button.classList.contains('active');
    button.setAttribute('aria-current', active ? 'true' : 'false');
  });
  document.querySelectorAll('[data-playlist]').forEach(button => {
    const active = button.classList.contains('active');
    button.setAttribute('aria-current', active ? 'true' : 'false');
  });
  document.querySelectorAll('[data-filter-preset]').forEach(button => {
    const active = button.classList.contains('active');
    button.setAttribute('aria-current', active ? 'true' : 'false');
  });
  document.querySelectorAll('[data-game]').forEach(card => {
    const id = Number(card.dataset.game);
    const selected = AppState.selectedId === id || selectedIds.has(id);
    // aria-selected is not valid on a plain button; aria-current marks the open/selected game.
    card.setAttribute('aria-current', selected ? 'true' : 'false');
  });
}

    async function refresh() {
      const state = await api('/api/library');
      AppState.games = state.games;
      AppState.playlists = state.playlists || [];
      AppState.filterPresets = state.filter_presets || state.settings?.filter_presets || AppState.appSettings.filter_presets || [];
      AppState.smartCollections = state.smart_collections || [];
      AppState.raConfigured = state.ra_configured;
      AppState.startupErrors = Array.isArray(state.startup_errors) ? state.startup_errors : [];
      AppState.sourceLabels = state.source_labels && typeof state.source_labels === 'object' ? state.source_labels : {};
      AppState.appSettings = state.settings || AppState.appSettings;
      AppState.discovery = state.discovery && typeof state.discovery === 'object' ? state.discovery : null;
      AppState.continueShelf = state.continue_shelf && typeof state.continue_shelf === 'object' ? state.continue_shelf : null;
      AppState.continueDiscoveryIds = resolveDiscoveryContinueIds(AppState.games, AppState.discovery);
      invalidateContinueShelfCache();
      AppState.mediaEpoch = state.media_epoch || 0;
      AppState._refreshCounter = (AppState._refreshCounter || 0) + 1;
      _trashItems = null;
      if (AppState.activePlaylist && !AppState.playlists.some(item => item.name === AppState.activePlaylist)) AppState.activePlaylist = '';
      if (AppState.selectedId !== null && !AppState.games.some(game => game.id === AppState.selectedId)) AppState.selectedId = null;
      for (const id of selectedIds) if (!AppState.games.some(game => game.id === id)) selectedIds.delete(id);
      render();
      applySidebarVisibility();
      applyLocaleStrings();
      applyStoredSort();
      dispatchStateRefreshed();
      if ($('insightsPanel')) $('insightsPanel').hidden = !AppState.games.length;
      // Let the boot turn paint the startup-error banner before a modal
      // setup dialog takes the top layer.
      if (!AppState.appSettings.welcome_completed && !AppState.games.length && !AppState.setupDismissed && !setupDismissedPersisted()) {
        setTimeout(() => openSetupCenter(), 0);
      }
      setTimeout(() => { try { warmSearchIndex(); } catch(error) { AppState.searchIndexError = error.message; } }, 0);
      const fingerprint = `${AppState.games.length}:${AppState.games[0]?.id || ''}:${AppState.games.at(-1)?.id || ''}`;
      if (lastFacetsFingerprint !== fingerprint) {
        lastFacetsFingerprint = fingerprint;
        (typeof requestIdleCallback === 'function' ? requestIdleCallback : setTimeout)(() => loadExplorerFacets().catch(() => {}));
      }
    }
    // Cross-module reactivity bus: modules that need to react to a library
    // refresh (Play Insights, future dashboards) listen on document.
    let stateRefreshTimer = 0;
    function dispatchStateRefreshed() {
      if (stateRefreshTimer) clearTimeout(stateRefreshTimer);
      stateRefreshTimer = setTimeout(() => {
        stateRefreshTimer = 0;
        document.dispatchEvent(new CustomEvent('app:state-refreshed'));
      }, 250);
    }
    function renderArtwork(game) {
      const items = artworkKinds.filter(([, , flag]) => game[flag]);
      return items.length ? `<div class="detail-card"><h3>Artwork</h3><div class="screenshot-grid">${items.map(([kind,label]) => kind === 'manual' ? `<button type="button" data-manual aria-label="Open ${escapeHtml(label)}"><div class="cover-title">${escapeHtml(label)}</div></button>` : `<button data-artwork="${kind}" aria-label="Open ${escapeHtml(label)}"><img src="${media(game,kind)}" alt="${escapeHtml(label)}" loading="lazy" decoding="async"></button>`).join('')}</div></div>` : '';
    }
    function arrangeGroups(visible) {
      const sort = $('sort').value;
      const groups = [];
      let current = '';
      visible.forEach((game, index) => {
        const label = sort === 'platform' ? (game.platform || '#') : sort === 'genre' ? (game.genre || '#') : (String(game.sort_title || game.name || '#').trim()[0] || '#').toUpperCase();
        if (label !== current) {
          current = label;
          groups.push({label, index});
        }
      });
      return groups;
    }
    function renderArrangeBar(visible) {
      const groups = arrangeGroups(visible);
      const bar = $('arrangeBar');
      if (!visible.length || groups.length < 4) {
        bar.hidden = true;
        bar.innerHTML = '';
        return;
      }
      bar.hidden = false;
      bar.innerHTML = groups.map(group => `<div class="arrange-marker" style="top:${(group.index / Math.max(visible.length - 1, 1)) * 100}%"><span>${escapeHtml(group.label)}</span></div>`).join('');
      const jumpToGroup = event => {
        if (event.type === 'keydown' && !['Enter', ' '].includes(event.key)) return;
        if (event.type === 'keydown') event.preventDefault();
        const rect = bar.getBoundingClientRect();
        const ratio = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
        const target = groups.reduce((best, group) => Math.abs(group.index / Math.max(visible.length - 1, 1) - ratio) < Math.abs(best.index / Math.max(visible.length - 1, 1) - ratio) ? group : best, groups[0]);
        const pane = gridPane();
        if (pane && gridRowHeight) {
          const row = Math.floor(target.index / Math.max(gridCols, 1));
          gridScrollTop = Math.max(0, row * gridRowHeight - pane.clientHeight / 2);
          pane.scrollTop = gridTopInPane() + gridScrollTop;
          renderGrid();
        } else {
          const card = document.querySelector(`[data-game="${visible[target.index].id}"]`);
          if (card) card.scrollIntoView({block:'nearest'});
        }
      };
      bar.onclick = jumpToGroup;
      bar.onkeydown = event => {
        if (event.key === 'Enter' || event.key === ' ') jumpToGroup({type:'keydown', key:event.key, preventDefault:() => {}, clientY:bar.getBoundingClientRect().top});
      };
    }
    function renderPlatformCategories() {
      requestFacetCounts();
      const counts = new Map(Object.entries(facetCountsForRender().platform_category));
      const items = [['all',`All (${AppState.games.length})`], ...[...counts].sort((a,b) => a[0].localeCompare(b[0])).map(([name,count]) => [name,`${name} (${count})`])];
      if (!$('platformCategories')) return;
      const excluded = new Set(AppState.filterExclusions.platform_category || []);
      $('platformCategories').innerHTML = items.map(([value,label]) => {
        const active = AppState.platformCategory === value;
        const isExcluded = excluded.has(value);
        return `<button class="platform ${active ? 'active is-included' : ''} ${isExcluded ? 'is-excluded' : ''}" data-platform-category="${escapeHtml(value)}" aria-pressed="${isExcluded ? 'mixed' : active ? 'true' : 'false'}">${escapeHtml(label)}</button>`;
      }).join('');
      document.querySelectorAll('[data-platform-category]').forEach(button => button.onclick = () => {
        leaveActivePreset();
        AppState.activePlaylist = '';
        AppState.selectedId = null;
        const value = button.dataset.platformCategory;
        if (value === 'all') {
          AppState.platformCategory = 'all';
          setFilterExclusions('platform_category', []);
        } else {
          cycleSingleFilter('platform_category', value);
        }
        render(); loadTheme();
      });
    }
    function renderPlatforms() {
      requestFacetCounts();
      const counts = new Map(Object.entries(facetCountsForRender().platform));
      const items = [['all',`All (${AppState.games.length})`], ...[...counts].sort((a,b) => a[0].localeCompare(b[0])).map(([name,count]) => [name,`${name} (${count})`])];
      const excluded = new Set(AppState.filterExclusions.platform || []);
      $('platforms').innerHTML = items.map(([value,label]) => {
        const active = AppState.platform === value;
        const isExcluded = excluded.has(value);
        return `<button class="platform ${active ? 'active is-included' : ''} ${isExcluded ? 'is-excluded' : ''}" data-platform="${escapeHtml(value)}" aria-pressed="${isExcluded ? 'mixed' : active ? 'true' : 'false'}">${escapeHtml(label)}</button>`;
      }).join('');
      $('platforms').querySelectorAll('[data-platform]').forEach(button => button.onclick = () => {
        leaveActivePreset();
        AppState.activePlaylist = '';
        AppState.selectedId = null;
        const value = button.dataset.platform;
        if (value === 'all') {
          AppState.platform = 'all';
          setFilterExclusions('platform', []);
        } else {
          cycleSingleFilter('platform', value);
        }
        render(); loadTheme();
      });
    }
    function renderPlaylists() {
      $('playlists').innerHTML = AppState.playlists.length ? AppState.playlists.map(item => `<div class="playlist-row"><button class="platform ${AppState.activePlaylist === item.name ? 'active' : ''}" data-playlist="${escapeHtml(item.name)}">${escapeHtml(item.name)} <small>${item.type === 'manual' ? `(${(item.members || []).length})` : '↻'}</small></button><button class="playlist-delete" data-delete-playlist="${escapeHtml(item.name)}" aria-label="Delete ${escapeHtml(item.name)}">×</button></div>`).join('') : '<span class="description sidebar-empty-hint">No playlists yet.</span>';
      document.querySelectorAll('[data-playlist]').forEach(button => button.onclick = () => {
        const item = AppState.playlists.find(playlist => playlist.name === button.dataset.playlist);
        if (!item) return;
        leaveActivePreset();
        AppState.activePlaylist = item.name;
        AppState.platform = item.rules.platform || 'all';
        $('view').value = [...$('view').options].some(option => option.value === item.rules.view) ? item.rules.view : 'all';
        $('sidebarSearch').value = item.type === 'manual' ? '' : item.rules.query || '';
        render();
        loadTheme();
      });
      document.querySelectorAll('[data-delete-playlist]').forEach(button => button.onclick = () => deletePlaylist(button.dataset.deletePlaylist));
    }
    function renderFilterPresets() {
      const container = $('filterPresets');
      if (!container) return;
      const isEmpty = !AppState.filterPresets.length;
      container.classList.toggle('sidebar-section-empty', isEmpty);
      if (container.previousElementSibling?.classList.contains('section-title')) {
        container.previousElementSibling.classList.toggle('sidebar-section-empty', isEmpty);
      }
      container.innerHTML = AppState.filterPresets.length ? AppState.filterPresets.map(item => `<div class="playlist-row"><button class="platform ${AppState.activeFilterPreset === item.name ? 'active' : ''}" data-filter-preset="${escapeHtml(item.name)}">${escapeHtml(item.name)}${item.bigbox_quick ? ' ★' : ''}</button><button class="playlist-delete" data-delete-preset="${escapeHtml(item.name)}" aria-label="Delete ${escapeHtml(item.name)}">×</button></div>`).join('') : '';
      document.querySelectorAll('[data-filter-preset]').forEach(button => button.onclick = () => {
        const item = AppState.filterPresets.find(preset => preset.name === button.dataset.filterPreset);
        if (!item) return;
        AppState.activeFilterPreset = item.name;
        AppState.activePlaylist = '';
        AppState.explorerRules = {};
        const rules = item.rules || {};
        AppState.platform = rules.platform || 'all';
        AppState.platformCategory = rules.platform_category || 'all';
        if (rules.view) $('view').value = [...$('view').options].some(option => option.value === rules.view) ? rules.view : 'all';
        if (rules.query !== undefined) $('sidebarSearch').value = rules.query || '';
        if (rules.esrb !== undefined && $('esrbFilter')) $('esrbFilter').value = rules.esrb || '';
        render();
        loadTheme();
      });
      document.querySelectorAll('[data-delete-preset]').forEach(button => button.onclick = async () => {
        const ok = await confirmAction({
          title: 'Delete preset',
          target: button.dataset.deletePreset,
          consequence: 'This filter preset will be removed from the library.',
          retained: 'Saved games and other presets remain.',
          recovery: 'Save a new preset from the current filters.',
          destructive: true,
          confirmLabel: 'Delete',
        });
        if (!ok) return;
        try {
          await api('/api/filter-presets/delete',{method:'POST',body:JSON.stringify({name:button.dataset.deletePreset})});
          if (AppState.activeFilterPreset === button.dataset.deletePreset) AppState.activeFilterPreset = '';
          await refresh();
          notify(t('notify.library.preset_deleted'));
        } catch(error) { notify(error.message); }
      });
      const quick = $('bigBoxQuickPreset');
      if (quick) {
        const quickItems = AppState.filterPresets.filter(item => item.bigbox_quick);
        quick.innerHTML = '<option value="">None</option>' + quickItems.map(item => `<option value="${escapeHtml(item.name)}">${escapeHtml(item.name)}</option>`).join('');
      }
    }
    function selectGame(id) {
      const pane = gridPane();
      if (pane) detailSheetScrollTop = pane.scrollTop;
      const wasCollapsed = $('details')?.classList.contains('details-collapsed');
      AppState.selectedId = id;
      try { localStorage.removeItem(DETAILS_COLLAPSED_KEY); } catch {}
      document.querySelectorAll('[data-game]').forEach(item => {
        const row = item.closest('.card,.list-row') || item;
        row.classList.toggle('selected', Number(item.dataset.game) === id);
      });
      applyDetailsLayout();
      renderDetails();
      if (wasCollapsed) {
        _gridGeoCache = null;
        renderGrid({ fromScroll: true });
      }
    }
    function imageMarkup(game, imageGroup) {
      const flags = {cover:'has_cover',background:'has_background',screenshot:'available_screenshots',clear_logo:'has_clear_logo',fanart:'has_fanart',banner:'has_banner',icon:'has_icon',box_back:'has_box_back',box_spine:'has_box_spine',box_3d:'has_box_3d',title_screen:'has_title_screen',cart_front:'has_cart_front',cart_back:'has_cart_back',disc:'has_disc',advertisement:'has_advertisement',manual:'has_manual'};
      const flag = flags[imageGroup];
      const available = imageGroup === 'screenshot' ? game.available_screenshots?.length : game[flag];
      if (imageGroup === 'manual') {
        if (available) return `<div class="cover manual-tile" data-manual-tile="${game.id}" role="button" tabindex="0" aria-label="Open manual for ${escapeHtml(game.name)}"><div class="cover-title">Manual</div></div>`;
        return `<div class="cover-title">${escapeHtml(game.name)}</div>`;
      }
      if (available || imageGroup === 'cover') {
        const index = imageGroup === 'screenshot' ? game.available_screenshots[0] : '';
        // Reserve the box before the image arrives (known ratio, else the portrait default) so the card
        // does not collapse to zero height and jump when the cover loads; the shimmer is then actually visible.
        const ratio = Number(AppState.coverRatios[game.id]);
        const reserve = !available && imageGroup === 'cover' ? '0.75' : ratio > 0.2 && ratio < 5 ? ratio.toFixed(3) : '0.72';
        const fallback = available ? '' : ' cover-placeholder';
        const source = imageGroup === 'cover' ? coverSource(game) : media(game,imageGroup,index);
        return `<img class="cover-skeleton${fallback}" style="aspect-ratio:${reserve}" src="${source}" alt="" loading="lazy" decoding="async" data-gid="${game.id}">`;
      }
      return `<div class="cover-title">${escapeHtml(game.name)}</div>`;
    }
    // Cover shape tracking: the load listener + render sweep record each cover's
    // natural aspect ratio (w/h) per game id. Unknown covers default to the
    // .cover-title fallback shape (portrait, aspect-ratio .72).
    let ratioRegroupTimer = null;
    let _coverRatiosRevision = 0;
    // Cover images load async; when a newly measured ratio moves a game into a
    // different bucket than the one the grid was rendered with, regroup once.
    // Debounced so lazy loads (which fire as covers scroll into view) batch
    // into a single render instead of one re-render per image.
    const recordCoverRatio = img => {
      if (img.naturalWidth <= 32) return;
      const gid = img.dataset.gid;
      const ratio = img.naturalWidth / img.naturalHeight;
      const prev = AppState.coverRatios[gid];
      AppState.coverRatios[gid] = ratio;
      if (prev !== ratio && coverBucketOf(prev) !== coverBucketOf(ratio)) {
        // F4: the revision is in the row-geometry cache key, and it used to be
        // bumped on *every* cover load. On the 20k fixture that is one cache miss
        // per cover as they scroll in, each re-walking groupedSections() and
        // rebuilding ~2,500 row objects -- so the debounce below batched the
        // render but not the geometry, and the comment's claim was half true.
        // Only a bucket change moves a card between sections, so only a bucket
        // change invalidates the layout.
        _coverRatiosRevision++;
        clearTimeout(ratioRegroupTimer);
        ratioRegroupTimer = setTimeout(() => { ratioRegroupTimer = null; renderGrid(); }, 150);
      }
    };
    function groupedSections(visible) {
      const buckets = {portrait:[],square:[],landscape:[]};
      visible.forEach(game => buckets[coverBucketOf(AppState.coverRatios[game.id])].push(game));
      const sections = [];
      for (const [key,label] of RATIO_BUCKETS) if (buckets[key].length) sections.push({key,label,games:buckets[key]});
      return sections;
    }
    function gridCellWidth() {
      const grid = $('grid');
      const style = getComputedStyle(grid);
      const gap = parseFloat(style.columnGap) || 0;
      const cols = Math.max(1, Math.floor((grid.clientWidth + gap) / (132 + gap)));
      return [(grid.clientWidth - (cols - 1) * gap) / cols, cols];
    }
    let groupedGeo = null, textBlockH = 62, ratioHeadH = 30;
    let _gridGeoCache = null;
    function gridRowsGeometry(sections) {
      const [cellW, cols] = gridCellWidth();
      const grouping = AppState.appSettings.cover_grouping || 'shape';
      // Lightweight fingerprint: section key + game count + first/last id.
      const sectionFp = sections.map(s => `${s.key}:${s.games.length}:${s.games.length ? s.games[0].id : ''}:${s.games.length ? s.games[s.games.length - 1].id : ''}`).join('|');
      const key = `${grouping}\0${cols}\0${cellW.toFixed(1)}\0${_coverRatiosRevision}\0${sectionFp}`;
      if (_gridGeoCache && _gridGeoCache.key === key) return _gridGeoCache.result;
      const rowGap = parseFloat(getComputedStyle($('grid')).rowGap) || 0;
      const rows = [];
      let top = 0;
      const showSectionHeaders = sections.length > 1;
      for (const section of sections) {
        if (showSectionHeaders) {
          rows.push({kind:'header', label:section.label, count:section.games.length, top, height:ratioHeadH});
          top += ratioHeadH + rowGap;
        }
        const cardRows = Math.ceil(section.games.length / cols);
        for (let r = 0; r < cardRows; r++) {
          const games = section.games.slice(r * cols, (r + 1) * cols);
          const minRatio = Math.min(...games.map(game => AppState.coverRatios[game.id] || RATIO_REP[section.key]));
          rows.push({kind:'cards', section, games, top, height:cellW / minRatio + textBlockH});
          top += cellW / minRatio + textBlockH + rowGap;
        }
      }
      const result = {rows, cols, totalHeight: top};
      _gridGeoCache = { key, result };
      return result;
    }
    function renderGroupedGrid(visible, imageGroup, fromScroll, motionClass) {
      const sections = groupedSections(visible);
      const {rows, cols, totalHeight} = gridRowsGeometry(sections);
      if (!isVirtualEnabled()) {
        let cardIndex = 0;
        const rendered = rows.map(row => row.kind === 'header'
          ? `<div class="ratio-head" role="presentation">${row.label}<span class="ratio-count">${row.count}</span></div>`
          : row.games.map(game => gridCardHTML(game, cardIndex++, imageGroup, fromScroll, motionClass, row.section.key)).join('')).join('');
        return {topSpacer:'', bottomSpacer:'', rendered, geometry:{rows, cols, totalHeight}};
      }
      const pane = gridPane();
      const paneHeight = pane ? pane.clientHeight : 0;
      const maxRow = Math.max(200, ...rows.map(row => row.height));
      const topLimit = gridScrollTop - 2 * maxRow, bottomLimit = gridScrollTop + paneHeight + 2 * maxRow;
      const windowRows = rows.filter(row => row.top + row.height > topLimit && row.top < bottomLimit);
      const firstTop = windowRows.length ? windowRows[0].top : 0;
      const lastBottom = windowRows.length ? windowRows[windowRows.length - 1].top + windowRows[windowRows.length - 1].height : 0;
      let cardIndex = 0;
      const rendered = windowRows.map(row => row.kind === 'header'
        ? `<div class="ratio-head" role="presentation">${row.label}<span class="ratio-count">${row.count}</span></div>`
        : row.games.map(game => gridCardHTML(game, cardIndex++, imageGroup, fromScroll, motionClass, row.section.key)).join('')).join('');
      return {topSpacer:`<div class="grid-spacer" aria-hidden="true" style="height:${firstTop}px;contain-intrinsic-size:auto ${firstTop}px"></div>`, bottomSpacer:`<div class="grid-spacer" aria-hidden="true" style="height:${Math.max(0, totalHeight - lastBottom)}px;contain-intrinsic-size:auto ${Math.max(0, totalHeight - lastBottom)}px"></div>`, rendered, geometry:{rows, cols, totalHeight}};
    }
    // True list position in visual order (grouped sections reorder), so a screen reader hears the real total
    // and place even though only a window of cards is in the DOM.
    let gridTotal = 0;
    let gridPos = new Map();
    function gridCardHTML(game, index, imageGroup, fromScroll, motionClass, bucketKey = '') {
      return `<article role="listitem" aria-setsize="${gridTotal}" aria-posinset="${gridPos.get(game.id) || ''}" class="card${motionClass} ${AppState.selectedId === game.id || selectedIds.has(game.id) ? 'selected' : ''}"${bucketKey ? ` data-ratio="${bucketKey}"` : ''}${fromScroll ? '' : ` style="--motion-index:${Math.min(index,10)}"`}>
        ${AppState.bulkMode ? `<input class="card-picker" type="checkbox" data-game-picker="${game.id}" ${selectedIds.has(game.id) ? 'checked' : ''} aria-label="Select ${escapeHtml(game.name)}">` : ''}
        <button type="button" class="card-main" data-game="${game.id}" aria-label="Open ${escapeHtml(game.name)}"><div class="cover ${AppState.appSettings.bigbox_mode === 'coverflow' ? 'jewel-3d' : ''}">${imageMarkup(game,imageGroup)}</div>
        <h3>${escapeHtml(game.name)}${game.moments_count ? `<span class="card-moments-count" aria-label="${escapeHtml(t('moments.count', {count: game.moments_count}))}">${escapeHtml(String(game.moments_count))}</span>` : ''}</h3><p>${escapeHtml(game.developer || game.platform || '')}</p>
        <div class="badge-row">${renderBadges(game)}</div></button>
        <div class="star-widget" data-star-game="${game.id}" role="radiogroup" aria-label="${escapeHtml(t('backlog.my_rating'))}">${[1,2,3,4,5].map(n => `<button type="button" class="star${n <= (game.user_rating || 0) ? ' on' : ''}" data-star="${n}" aria-label="${n} ${escapeHtml(t('backlog.stars'))}">★</button>`).join('')}</div>
        ${game.moments_count ? `<button type="button" class="card-moments" data-moments-card="${game.id}" aria-label="${escapeHtml(t('moments.open_card', {count: game.moments_count}))}">${escapeHtml(t('moments.tab'))}</button>` : ''}
      </article>`;
    }
    let gridScrollTop = 0, gridRowHeight = 0, gridCols = 1;
    const gridPane = () => document.querySelector('main.library');
    // ── Navigation support (static/navigation.js, 1.8.0) ────────────────────
    function visibleGameIds() {
      return visibleGames().map(game => game.id);
    }
    function gridMetrics() {
      const pane = gridPane();
      const rows = gridRowHeight ? Math.max(1, Math.floor((pane ? pane.clientHeight : 600) / gridRowHeight)) : 6;
      return { cols: Math.max(gridCols, 1), page: Math.max(rows * Math.max(gridCols, 1), 1) };
    }
    // Focus the game at *index* in the current view, revealing it when the
    // virtual window has scrolled it out of the DOM, and syncing the details
    // pane. Returns the game id (or null for an empty view).
    function focusGameIndex(index) {
      const ids = visibleGameIds();
      if (!ids.length) return null;
      const clamped = Math.max(0, Math.min(ids.length - 1, index));
      const id = ids[clamped];
      selectGame(id);
      const pane = gridPane();
      const card = document.querySelector(`[data-game="${id}"]`);
      if (card) {
        card.focus();
        return id;
      }
      if (!pane) return id;
      // Not rendered: scroll its row into view and re-render the window.
      if (groupedGeo) {
        let count = 0;
        for (const row of groupedGeo.rows) {
          if (row.kind === 'header') continue;
          if (count + row.games.length > clamped) {
            pane.scrollTop = gridTopInPane() + row.top;
            break;
          }
          count += row.games.length;
        }
      } else if (gridRowHeight) {
        const cols = Math.max(gridCols, 1);
        const row = Math.floor(clamped / cols);
        const rows = Math.ceil(ids.length / cols);
        pane.scrollTop = gridTopInPane() + Math.min(row * gridRowHeight, Math.max(0, rows * gridRowHeight - pane.clientHeight));
      }
      renderGrid({ fromScroll: true });
      document.querySelector(`[data-game="${id}"]`)?.focus();
      return id;
    }
    function focusSelectedGame() {
      if ($('bigBox') && !$('bigBox').hidden) return false;
      if (document.querySelector('dialog[open]')) return false;
      const active = document.activeElement;
      if (active && active !== document.body && ['INPUT', 'TEXTAREA', 'SELECT'].includes(active.tagName)) return false;
      const ids = visibleGameIds();
      if (!ids.length) return false;
      const id = ids.includes(AppState.selectedId) ? AppState.selectedId : ids[0];
      const card = document.querySelector(`[data-game="${id}"]`);
      if (card) {
        card.focus({ preventScroll: true });
        return true;
      }
      return focusGameIndex(ids.indexOf(id)) !== null;
    }
    function measureGridLayout() {
      const grid = $('grid');
      if (!grid) return;
      const cards = grid.querySelectorAll('.card, .list-row');
      const firstCard = cards[0];
      if (!firstCard) { gridRowHeight = 0; gridCols = 1; return; }
      const style = getComputedStyle(grid);
      const rowGap = parseFloat(style.rowGap) || 0;
      if (grid.classList.contains('list-view')) { gridCols = 1; gridRowHeight = firstCard.offsetHeight + rowGap; return; }
      const columnGap = parseFloat(style.columnGap) || 0;
      gridCols = Math.max(1, Math.floor((grid.clientWidth + columnGap) / (firstCard.offsetWidth + columnGap)));
      if (groupedGeo) {
        gridCols = groupedGeo.cols;
        const card = grid.querySelector('.card');
        if (card) {
          const cover = card.querySelector('.cover');
          if (cover) textBlockH = card.offsetHeight - cover.offsetHeight;
        }
        const head = grid.querySelector('.ratio-head');
        if (head) ratioHeadH = head.offsetHeight;
        gridRowHeight = Math.max(200, ...groupedGeo.rows.map(row => row.height));
        return;
      }
      // Grid rows are sized by their tallest card. Natural-ratio covers make
      // card heights vary, so use the tallest card in the first row instead of
      // a single-card sample, otherwise the virtual window drifts on scroll.
      let rowHeight = 0;
      for (let i = 0; i < Math.min(gridCols, cards.length); i++) rowHeight = Math.max(rowHeight, cards[i].offsetHeight);
      gridRowHeight = rowHeight + rowGap;
      lastMeasuredRowHeight = gridRowHeight;
    }
    // F3: `gridWindow` treated "row height unknown" as "render everything", so
    // any reset of `gridRowHeight` before a render stringified the entire result
    // set into innerHTML -- 20,000 <button class="list-row"> elements in List
    // view on every window resize, and again on every "filter to 0 results,
    // then clear filters". PERF.md treats the 20k budget as blocking, so this was
    // a gate failure, not just jank.
    //
    // The last *measured* height is the right fallback: the reset exists because
    // a resize may have changed the column count, and an estimate derived from a
    // real measurement is a far better window than "all of it". It is only ever
    // a fallback, so a genuine first paint with no measurement yet still renders
    // in full.
    let lastMeasuredRowHeight = 0;
    function gridWindow(total) {
      if (!isVirtualEnabled()) return [0, total];
      const rowHeight = gridRowHeight || lastMeasuredRowHeight;
      if (!rowHeight) return [0, total];
      const pane = gridPane();
      const paneHeight = pane ? pane.clientHeight : 0;
      const rows = Math.ceil(total / Math.max(gridCols, 1));
      const firstRow = Math.max(0, Math.floor(gridScrollTop / rowHeight) - 2);
      const lastRow = Math.min(rows - 1, Math.ceil((gridScrollTop + paneHeight) / rowHeight) + 2);
      return [Math.min(total, firstRow * gridCols), Math.min(total, (lastRow + 1) * gridCols)];
    }
    // Entrance animation is for view changes (first paint, platform/playlist/preset/view switch), never for
    // data-driven re-renders (search keystrokes, favourite, bulk toggle, resize, cover-ratio regroup): those
    // would replay the whole grid's fade-in on every keystroke (ADR 0063).
    let lastGridViewKey = null;
    // Where focus goes when the card that had it is no longer rendered. The grid
    // container itself is the right answer: it is always present, it is inside
    // the pane the keyboard handler is bound to, and it is the element a screen
    // reader should announce as "the list, which changed". A card that is merely
    // scrolled out of the virtual window is the *other* case and is handled by
    // scrolling it back in, not by this.
    function focusGridFallback() {
      const grid = $('grid');
      if (!grid) return;
      if (!grid.hasAttribute('tabindex')) {
        grid.setAttribute('tabindex', '-1');
        grid.setAttribute('role', grid.getAttribute('role') || 'list');
      }
      grid.focus({ preventScroll: true });
    }
    function renderGrid({fromScroll} = {}) {
      if (!fromScroll) renderHomeHero();
      if (isTrashView()) { renderTrashView({fromScroll}); return; }
      const pane = gridPane();
      if (pane) gridScrollTop = Math.max(0, pane.scrollTop - gridTopInPane());
      const visible = visibleGames();
      const explicitImageGroup = AppState.activePlaylist ? AppState.appSettings.image_group_by_playlist?.[AppState.activePlaylist] : AppState.platform !== 'all' ? AppState.appSettings.image_group_by_platform?.[AppState.platform] : AppState.appSettings.image_group;
      const effectiveImageGroup = explicitImageGroup || (AppState.platform === 'all' && !AppState.activePlaylist ? 'cover' : 'default');
      const imageGroup = effectiveImageGroup === 'default' ? AppState.appSettings.image_group || 'cover' : effectiveImageGroup;
      // Scroll-triggered renders only repaint the virtual window. The chrome
      // below is state-driven and never changes while scrolling, so touching it
      // on every row crossing is pure layout waste on the slow webview.
      if (!fromScroll) {
        $('imageGroup').value = effectiveImageGroup;
        $('grouping').value = AppState.appSettings.cover_grouping || 'shape';
        $('bulkButton').textContent = AppState.bulkMode ? selectedIds.size ? `Edit ${selectedIds.size} Selected` : 'Cancel Bulk Edit' : 'Bulk Edit';
        $('libraryTitle').textContent = AppState.activeFilterPreset || AppState.activePlaylist || (AppState.platform === 'all' ? $('view').selectedOptions[0].text : AppState.platform);
        // FE-145: the count was hardcoded English ("1 game" / "5 games"), so the
        // library meta line stayed English in every locale. `t()` picks the
        // `_one` variant for a count of 1; see i18n.js pluralVariant().
        $('libraryMeta').textContent = AppState.bulkMode
          ? `${t('library.bulk_selected', { count: selectedIds.size })} · ${t('library.bulk_shown', { count: visible.length })}`
          : t('library.games_count', { count: visible.length });
        $('surpriseButton').disabled = !visible.length;
        $('status').textContent = `${t('library.games_count', { count: AppState.games.length })} · ${t('library.local_library_meta')}`;
        renderMissingFilesBanner(visible);
      }
      if (!visible.length) {
        $('grid').className = 'grid';
        $('grid').removeAttribute('role');
        $('grid').innerHTML = AppState.games.length
          ? `<div class="empty"><div><h2>${escapeHtml(t('library.no_match_title'))}</h2><p>${escapeHtml(t('library.no_match_hint'))}</p><div class="empty-actions"><button type="button" id="emptyClearFilters">${escapeHtml(t('library.clear_filters'))}</button></div></div></div>`
          : `<div class="empty"><div class="empty-hero">
  <svg class="empty-art" viewBox="0 0 160 120" aria-hidden="true">
    <rect class="empty-art-case" x="14" y="28" width="34" height="72" rx="4"/>
    <rect class="empty-art-case" x="58" y="18" width="44" height="88" rx="4"/>
    <rect class="empty-art-case" x="112" y="34" width="32" height="66" rx="4"/>
    <path class="empty-art-spark" d="M78 6l3 8 8 3-8 3-3 8-3-8-8-3 8-3z"/>
  </svg>
  <p class="empty-kicker">${escapeHtml(t('library.empty_kicker'))}</p>
  <h2>${escapeHtml(t('library.empty_title'))}</h2>
  <p>${escapeHtml(t('library.empty_body'))}</p>
  <div class="empty-actions">
    <button type="button" id="emptyScanFolder">${escapeHtml(t('library.empty_scan_folder'))}</button>
    <button type="button" class="empty-secondary" id="emptyConnectStore">${escapeHtml(t('library.empty_connect_store'))}</button>
    <button type="button" class="empty-secondary" id="emptyAddOne">${escapeHtml(t('library.empty_add_one'))}</button>
  </div>
  <button type="button" class="empty-link" id="emptySetupLibrary">${escapeHtml(t('library.empty_setup_link'))}</button>
  <p class="empty-hint">${escapeHtml(t('library.empty_drag_hint'))}</p>
</div></div>`;
        if ($('emptyClearFilters')) $('emptyClearFilters').onclick = () => { AppState.smartFilterRules = {}; resetQuery(); render(); };
        if ($('emptySetupLibrary')) $('emptySetupLibrary').onclick = () => openSetupCenter();
        if ($('emptyScanFolder')) $('emptyScanFolder').onclick = () => importFolder();
        if ($('emptyConnectStore')) $('emptyConnectStore').onclick = () => $('storefrontButton')?.click();
        if ($('emptyAddOne')) $('emptyAddOne').onclick = () => openGameDialog();
        gridRowHeight = 0;
        renderArrangeBar(visible);
        return;
      }
      const listView = (AppState.appSettings.library_view || 'grid') === 'list';
      if ($('displayMenuWrap')) $('displayMenuWrap').hidden = listView;
      $('grid').className = listView ? 'list-view' : 'grid';
      // contain-intrinsic-size bookkeeping for virtual rows (skip when virtual disabled)
      if (isVirtualEnabled()) $('grid').style.containIntrinsicSize = 'auto 800px';
      else $('grid').style.containIntrinsicSize = '';
      const total = visible.length;
      const grouped = !listView && (AppState.appSettings.cover_grouping || 'shape') === 'shape';
      if (listView) $('grid').removeAttribute('role'); else $('grid').setAttribute('role', 'list');
      gridTotal = total;
      gridPos = new Map();
      (grouped ? groupedSections(visible).flatMap(section => section.games) : visible).forEach((game, i) => gridPos.set(game.id, i + 1));
      // Entrance animation only runs on full (state-driven) renders; scroll
      // renders must not re-trigger the staggered surface-in on every row
      // crossing. fromScroll drops both the class and the inline delay.
      const viewKey = [AppState.platform, AppState.activePlaylist, AppState.activeFilterPreset, $('view')?.value, listView].join('|');
      const animate = !fromScroll && viewKey !== lastGridViewKey;
      if (!fromScroll) lastGridViewKey = viewKey;
      const motionClass = animate ? ' motion-enter' : '';
      let topSpacer = '', bottomSpacer = '', rendered = '';
      if (grouped) {
        const result = renderGroupedGrid(visible, imageGroup, !animate, motionClass);
        topSpacer = result.topSpacer; bottomSpacer = result.bottomSpacer; rendered = result.rendered;
        groupedGeo = result.geometry;
      } else {
        groupedGeo = null;
        const [start, end] = gridWindow(total);
        const rows = Math.ceil(total / Math.max(gridCols, 1));
        const topHeight = Math.floor(start / Math.max(gridCols, 1)) * gridRowHeight;
        const bottomHeight = gridRowHeight ? Math.max(0, rows - Math.ceil(end / Math.max(gridCols, 1))) * gridRowHeight : 0;
        if (!isVirtualEnabled()) {
          topSpacer = ''; bottomSpacer = '';
        } else {
          topSpacer = gridRowHeight ? `<div class="grid-spacer" aria-hidden="true" style="height:${topHeight}px;contain-intrinsic-size:auto ${topHeight}px"></div>` : '';
          bottomSpacer = gridRowHeight ? `<div class="grid-spacer" aria-hidden="true" style="height:${bottomHeight}px;contain-intrinsic-size:auto ${bottomHeight}px"></div>` : '';
        }
        const chunk = isVirtualEnabled() ? visible.slice(start, end) : visible;
        rendered = chunk.map((game,index) => listView
           ? `<button type="button" class="list-row${motionClass} ${AppState.selectedId === game.id || selectedIds.has(game.id) ? 'selected' : ''}"${!animate ? '' : ` style="--motion-index:${Math.min(index,10)}"`} data-game="${game.id}" aria-label="Open ${escapeHtml(game.name)}"><strong>${escapeHtml(game.name)}<span class="badge-row">${renderBadges(game, { omit: ['progress', 'rating'] })}</span></strong><span>${escapeHtml(game.platform || '')}</span><span>${escapeHtml(game.genre || '')}</span><span>${escapeHtml(game.esrb || '-')}</span><span>${escapeHtml(game.progress || '')}</span><span>${game.play_count || 0}</span><span>${game.rating || ''}</span></button>`
           : gridCardHTML(game, index, imageGroup, !animate, motionClass)).join('');
      }
      const focusedGameId = $('grid')?.contains(document.activeElement) ? document.activeElement?.closest?.('[data-game]')?.dataset.game : null;
      const focusedPickerId = $('grid')?.contains(document.activeElement) ? document.activeElement?.closest?.('[data-game-picker]')?.dataset.gamePicker : null;
      const listHeadCell = (key, label) => key
        ? `<span role="columnheader" class="list-head-col" aria-sort="${(AppState.appSettings.list_sort || 'title') === key ? (AppState.appSettings.list_sort_dir === 'reversed' ? 'descending' : 'ascending') : 'none'}"><button type="button" class="list-head-cell" data-list-sort="${key}">${label}${(AppState.appSettings.list_sort || 'title') === key ? (AppState.appSettings.list_sort_dir === 'reversed' ? ' ↓' : ' ↑') : ''}</button></span>`
        : `<span>${label}</span>`;
      const listHead = `<div class="list-head" role="row">${listHeadCell('title','Title')}${listHeadCell('platform','Platform')}${listHeadCell('genre','Genre')}<span role="columnheader">ESRB</span><span role="columnheader">Progress</span><span role="columnheader">Plays</span>${listHeadCell('rating','Rating')}</div>`;
      $('grid').innerHTML = listView ? `${listHead}${topSpacer}${rendered}${bottomSpacer}` : `${topSpacer}${rendered}${bottomSpacer}`;
      // After virtual render, observe spacers via IntersectionObserver
      if (isVirtualEnabled()) ensureVirtualObserver();
      document.querySelectorAll('#grid img[data-gid]').forEach(img => { if (img.complete) { img.classList.remove('cover-skeleton'); recordCoverRatio(img); } });
      // Set fetchPriority via DOM property to avoid per-render string churn.
      if (typeof HTMLImageElement !== 'undefined' && 'fetchPriority' in HTMLImageElement.prototype) {
        document.querySelectorAll('#grid img[data-gid]').forEach(img => { img.fetchPriority = Number(img.dataset.gid) === AppState.selectedId ? 'high' : 'low'; });
      }
      document.querySelectorAll('[data-game]').forEach(card => card.onclick = event => {
        const id = Number(card.dataset.game);
        if (event.shiftKey || event.ctrlKey || event.metaKey || AppState.bulkMode) {
          if (event.shiftKey && AppState.selectedId !== null) {
            const ids = visible.map(game => game.id);
            const startIndex = ids.indexOf(AppState.selectedId), endIndex = ids.indexOf(id);
            if (startIndex >= 0 && endIndex >= 0) ids.slice(Math.min(startIndex,endIndex), Math.max(startIndex,endIndex) + 1).forEach(value => selectedIds.add(value));
          } else {
            selectedIds.has(id) ? selectedIds.delete(id) : selectedIds.add(id);
          }
          AppState.selectedId = id;
          if (!AppState.bulkMode) { AppState.bulkMode = true; notify(t('notify.library.selection_mode')); }
          renderGrid();
        } else {
          selectGame(id);
        }
      });
      document.querySelectorAll('[data-game-picker]').forEach(input => input.onchange = () => {
        const id = Number(input.dataset.gamePicker);
        input.checked ? selectedIds.add(id) : selectedIds.delete(id);
        input.closest('.card')?.classList.toggle('selected', input.checked || AppState.selectedId === id);
        // F13: the picker is a sibling of .card-main, so its click never reached
        // the [data-game] handler and the bulk-mode count kept whatever it said
        // when the mode was entered. Re-render so the selection count, the
        // Edit-Selected button and the card classes all agree with selectedIds.
        renderGrid();
      });
      document.querySelectorAll('[data-moments-card]').forEach(button => button.onclick = event => {
        event.preventDefault();
        event.stopPropagation();
        selectGame(Number(button.dataset.momentsCard));
        setTimeout(() => document.getElementById('momentsTab')?.click(), 0);
      });
      document.querySelectorAll('[data-star-game]').forEach(wrap => {
        const id = Number(wrap.dataset.starGame);
        wrap.querySelectorAll('.star').forEach(button => button.onclick = async event => {
          event.preventDefault();
          event.stopPropagation();
          try {
            await api('/api/v2/library/rating/set', { method: 'POST', body: JSON.stringify({ id, game_id: gameIdOf(id), user_rating: Number(button.dataset.star) }) });
            const game = AppState.games.find(item => item.id === id);
            if (game) game.user_rating = Number(button.dataset.star);
            renderGrid();
          } catch(error) { notify(error.message); }
        });
      });
      document.querySelectorAll('[data-list-sort]').forEach(button => button.onclick = () => toggleListSort(button.dataset.listSort));
      document.querySelectorAll('[data-manual-tile]').forEach(tile => {
        const game = AppState.games.find(item => item.id === Number(tile.dataset.manualTile));
        if (!game) return;
        const open = event => { event.stopPropagation(); openManualReader(game); };
        tile.onclick = open;
        tile.onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(event); } };
      });
      renderArrangeBar(visible);
      markFilterAria();
      if (focusedGameId && (!document.activeElement || document.activeElement === document.body)) {
        // F6: the optional chain made a card that filtered out of the new window
        // a silent no-op, so focus fell to <body> and arrow-key navigation and
        // Enter-to-launch both stopped responding. There is no card to focus, so
        // hand focus to the control the user is actually driving instead of
        // dropping it on the document.
        const card = document.querySelector(`[data-game="${focusedGameId}"]`);
        if (card) card.focus({ preventScroll: true });
        else focusGridFallback();
      } else if (focusedPickerId && (!document.activeElement || document.activeElement === document.body)) {
        const picker = document.querySelector(`[data-game-picker="${focusedPickerId}"]`);
        if (picker) picker.focus({ preventScroll: true });
        else focusGridFallback();
      }
      const measuredBefore = gridRowHeight;
      measureGridLayout();
      if (!measuredBefore && gridRowHeight && total) renderGrid({fromScroll});
      syncHash();
    }
    const HERO_DISMISSED_KEY = 'openbox.hero.dismissed';
    let _continueShelfCache = null;
    let _continueShelfCacheKey = '';
    let _continueActiveGameId = '';
    let _continueLastRenderKey = '';
    let _continueProbeController = null;
    let _continueProbeTimer = 0;
    let _continueProbeGen = 0;
    let _continueLocaleGen = 0;

    function isRestrictedContext() {
      if (AppState.appSettings?.museum_kiosk_enabled) return true;
      const saver = $('screenSaver');
      if (saver && !saver.hidden) return true;
      return false;
    }

    function isHistoryTrackingEnabled() {
      return AppState.appSettings?.track_session_history !== false
        && AppState.appSettings?.history_enabled !== false;
    }

    function invalidateContinueShelfCache() {
      _continueShelfCache = null;
      _continueShelfCacheKey = '';
      _continueLastRenderKey = '';
    }

    function abortContinueProbes() {
      if (_continueProbeTimer) {
        clearTimeout(_continueProbeTimer);
        _continueProbeTimer = 0;
      }
      _continueProbeGen += 1;
      _continueProbeController?.abort();
      _continueProbeController = null;
    }

    function getDerivedContinueShelf({ isBigBox = false } = {}) {
      const restricted = isRestrictedContext();
      const historyEnabled = isHistoryTrackingEnabled();
      const runningKey = (AppState.runningGames || []).map(s => String(s?.game_id || '')).sort().join(',');
      const rev = AppState.continueShelf?.revision ?? 'legacy';
      const pinKey = (AppState.continueShelf?.pins || []).map(p => `${p.game_id}:${p.moment_id || ''}:${p.moment_missing ? '1' : '0'}`).join('|');
      const hiddenKey = isBigBox
        ? `${(AppState.appSettings?.bigbox_hidden_platforms || []).join(',')}|${(AppState.appSettings?.bigbox_hidden_categories || []).join(',')}`
        : '';
      const cacheKey = `${AppState._refreshCounter || 0}:${rev}:${pinKey}:${runningKey}:${historyEnabled}:${restricted}:${isBigBox}:${hiddenKey}`;
      if (!isBigBox && _continueShelfCache && _continueShelfCacheKey === cacheKey) {
        return _continueShelfCache;
      }
      const derived = selectContinueShelf({
        games: AppState.games,
        continueShelf: AppState.continueShelf,
        discovery: AppState.discovery,
        discoveryIds: Array.isArray(AppState.continueDiscoveryIds) ? AppState.continueDiscoveryIds : null,
        historyEnabled,
        isBigBox,
        hiddenPlatforms: AppState.appSettings?.bigbox_hidden_platforms || [],
        hiddenCategories: AppState.appSettings?.bigbox_hidden_categories || [],
        platformCategoryFor,
        runningGames: AppState.runningGames || [],
        restricted,
      });
      if (!isBigBox) {
        _continueShelfCache = derived;
        _continueShelfCacheKey = cacheKey;
      }
      return derived;
    }

    function isGamePinned(gameId) {
      const gid = String(gameId || '').trim();
      if (!gid || !Array.isArray(AppState.continueShelf?.pins)) return false;
      return AppState.continueShelf.pins.some(p => String(p?.game_id || '').trim() === gid);
    }

    function pinnedMomentForGame(gameId) {
      const gid = String(gameId || '').trim();
      if (!gid || !Array.isArray(AppState.continueShelf?.pins)) return '';
      const pin = AppState.continueShelf.pins.find(p => String(p?.game_id || '').trim() === gid);
      return pin && typeof pin.moment_id === 'string' ? pin.moment_id : '';
    }

    async function choosePinReplacement(pins) {
      const choices = (pins || [])
        .map(pin => {
          const g = AppState.games.find(item => String(item.game_id || '') === String(pin.game_id || ''));
          if (!g || g.hidden) return null;
          const label = `${g.name}${g.platform ? ` (${g.platform})` : ''}`;
          return { value: String(pin.game_id), label };
        })
        .filter(Boolean);
      if (!choices.length) return null;
      return promptChoice({
        title: t('continue.replace_title'),
        message: t('continue.replace_message'),
        label: t('continue.replace_label'),
        choices,
        defaultValue: choices[choices.length - 1].value,
      });
    }

    async function pinGameToContinue({ gameId, momentId = null, replaceGameId = null, silent = false } = {}) {
      const gid = String(gameId || '').trim();
      if (!gid || !AppState.continueShelf) return { ok: false, error: null };
      const expectedRevision = Number.isInteger(AppState.continueShelf.revision) ? AppState.continueShelf.revision : 0;
      const body = {
        action: 'pin',
        game_id: gid,
        expected_revision: expectedRevision,
      };
      if (momentId) body.moment_id = String(momentId).trim();
      if (replaceGameId) body.replace_game_id = String(replaceGameId).trim();
      try {
        const result = await api('/api/v2/library/pins', { method: 'POST', body: JSON.stringify(body) });
        if (result?.continue_shelf) {
          AppState.continueShelf = result.continue_shelf;
          invalidateContinueShelfCache();
          _continueActiveGameId = gid;
          renderHomeHero();
          const selected = AppState.games.find(item => item.id === AppState.selectedId);
          if (selected && String(selected.game_id || '') === gid) updateDetailsPinButton(selected);
        }
        if (!silent) notify(t('continue.pin_saved'));
        document.dispatchEvent(new CustomEvent('continue:pins-changed', { detail: { continueShelf: AppState.continueShelf } }));
        return { ok: true, continueShelf: AppState.continueShelf };
      } catch (error) {
        if (error?.code === 'PINS_FULL' && error?.detail?.continue_shelf) {
          AppState.continueShelf = error.detail.continue_shelf;
          invalidateContinueShelfCache();
          const chosen = await choosePinReplacement(AppState.continueShelf.pins);
          if (!chosen) return { ok: false, cancelled: true, error };
          return pinGameToContinue({ gameId: gid, momentId, replaceGameId: chosen, silent });
        }
        if (error?.code === 'PIN_REVISION_CONFLICT') {
          if (error?.detail?.continue_shelf) {
            AppState.continueShelf = error.detail.continue_shelf;
            invalidateContinueShelfCache();
            renderHomeHero();
          } else {
            refresh().catch(() => {});
          }
          if (!silent) notify(t('continue.pin_conflict'));
          return { ok: false, conflict: true, error };
        }
        if (!silent) notify(error?.message || t('continue.pin_failed'));
        return { ok: false, error };
      }
    }

    async function unpinGameFromContinue({ gameId, silent = false } = {}) {
      const gid = String(gameId || '').trim();
      if (!gid || !AppState.continueShelf) return { ok: false };
      const expectedRevision = Number.isInteger(AppState.continueShelf.revision) ? AppState.continueShelf.revision : 0;
      try {
        const result = await api('/api/v2/library/pins', {
          method: 'POST',
          body: JSON.stringify({ action: 'unpin', game_id: gid, expected_revision: expectedRevision }),
        });
        if (result?.continue_shelf) {
          AppState.continueShelf = result.continue_shelf;
          invalidateContinueShelfCache();
          renderHomeHero();
          const selected = AppState.games.find(item => item.id === AppState.selectedId);
          if (selected && String(selected.game_id || '') === gid) updateDetailsPinButton(selected);
        }
        if (!silent) notify(t('continue.pin_removed'));
        document.dispatchEvent(new CustomEvent('continue:pins-changed', { detail: { continueShelf: AppState.continueShelf } }));
        return { ok: true, continueShelf: AppState.continueShelf };
      } catch (error) {
        if (error?.code === 'PIN_REVISION_CONFLICT') {
          if (error?.detail?.continue_shelf) {
            AppState.continueShelf = error.detail.continue_shelf;
            invalidateContinueShelfCache();
            renderHomeHero();
          } else {
            refresh().catch(() => {});
          }
          if (!silent) notify(t('continue.pin_conflict'));
          return { ok: false, conflict: true, error };
        }
        if (!silent) notify(error?.message || t('continue.pin_failed'));
        return { ok: false, error };
      }
    }

    async function confirmAndPreflightGame(game) {
      if (!game?.game_id) return false;
      if (game.launch_confirm) {
        const ok = await confirmAction({
          title: 'Launch game',
          target: game.name || 'Untitled',
          consequence: 'Launch now?',
          confirmLabel: 'Launch',
        });
        if (!ok) return false;
      }
      const preflight = await api('/api/v2/launch/preflight', {
        method: 'POST',
        body: JSON.stringify({ game_id: game.game_id, candidate: null }),
      });
      if (preflight.status === 'blocked') {
        const messages = (preflight.checks || []).map(check => check.message).filter(Boolean);
        notify(messages.join(' · ') || 'Launch blocked');
        return false;
      }
      if (preflight.status === 'warning') {
        const warnings = (preflight.checks || []).filter(check => check.severity === 'warning').map(check => check.message).filter(Boolean);
        const ok = await confirmAction({
          title: 'Launch warning',
          message: warnings.join('\n') || 'Some launch checks reported warnings.',
          consequence: 'Continue launching anyway?',
        });
        if (!ok) return false;
      }
      return true;
    }

    async function launchResumeCheckpoint(game, status, trigger = null) {
      if (!game?.game_id || !isResumeCheckpointReady(status)) return false;
      setButtonBusy(trigger, true);
      try {
        const ok = await confirmAndPreflightGame(game);
        if (!ok) return false;
        // Never send allow_stale from the shelf; validate expected_capture_id.
        await api('/api/v2/resume', {
          method: 'POST',
          body: JSON.stringify({
            game_id: game.game_id,
            expected_capture_id: String(status.state.capture_id),
          }),
        });
        notify(t('moments.resume_started'));
        await refresh();
        return true;
      } catch (error) {
        if (error?.code === 'RESUME_CAPTURE_CHANGED' || error?.code === 'CONFLICT') {
          notify(t('continue.checkpoint_changed'));
        } else {
          notify(error?.message || t('moments.resume_unavailable'));
        }
        return false;
      } finally {
        setButtonBusy(trigger, false);
      }
    }

    async function launchBookmarkSnapshot(game, momentItem, resumeStatus = null, trigger = null) {
      if (!game?.game_id || !momentItem?.moment_id) return false;
      setButtonBusy(trigger, true);
      try {
        const bmCaptured = momentItem.resume_state?.captured_at || momentItem.created_at || '';
        const latestCaptured = resumeStatus?.state?.captured_at || '';
        if (isBookmarkOlderThanLatest(bmCaptured, latestCaptured)) {
          const okOlder = await confirmAction({
            title: t('continue.older_bookmark_title'),
            message: t('continue.older_bookmark_message', {
              bookmark_date: formatShortShelfDate(bmCaptured),
              latest_date: formatShortShelfDate(latestCaptured),
            }),
            consequence: t('continue.older_bookmark_consequence'),
            confirmLabel: t('continue.older_bookmark_confirm'),
          });
          if (!okOlder) return false;
        }
        const ok = await confirmAndPreflightGame(game);
        if (!ok) return false;
        await api('/api/v2/moments/resume', {
          method: 'POST',
          body: JSON.stringify({ game_id: game.game_id, moment_id: momentItem.moment_id }),
        });
        notify(t('moments.resume_started'));
        await refresh();
        return true;
      } catch (error) {
        notify(error?.message || t('moments.resume_unavailable'));
        return false;
      } finally {
        setButtonBusy(trigger, false);
      }
    }

    function shelfSourceLabel(game) {
      const raw = String(game?.source || '').trim();
      if (!raw) return '';
      return AppState.sourceLabels?.[raw] || raw;
    }

    function shelfPrimaryLabel(action) {
      if (action === 'running') return t('continue.running_now');
      if (action === 'locate') return t('continue.locate_game');
      if (action === 'install') return t('continue.install');
      if (action === 'setup_launch') return t('continue.setup_launch');
      return t('continue.play');
    }

    async function runShelfPrimaryAction(item, trigger) {
      const game = item?.game;
      if (!game) return;
      if (item.action === 'running') {
        openSessions();
        return;
      }
      if (item.action === 'locate') {
        openRepairWizard();
        return;
      }
      if (item.action === 'setup_launch') {
        try {
          if (await convertShelfEntry(game)) {
            await refresh();
            notify(t('notify.library.shelf_ready'));
          }
        } catch (error) { notify(error.message); }
        return;
      }
      if (item.action === 'install') {
        if (game.steam_installable) {
          try {
            await api('/api/v2/game/store-action', {
              method: 'POST',
              body: JSON.stringify({ id: game.id, game_id: game.game_id, action: 'install' }),
            });
            notify(t('notify.app.steam_install_queued'));
          } catch (error) { notify(error.message); }
        } else if (game.gameyfin_id && !game.store_installed) {
          await installGameyfin(game);
        }
        return;
      }
      await launch(game, trigger);
    }

    function scheduleContinueSettledProbe(item, { immediate = false } = {}) {
      abortContinueProbes();
      if (!item || !item.gameId || isRestrictedContext()) return;
      const host = $('homeHero');
      if (!host || host.hidden) return;
      const expectedGameId = item.gameId;
      const generation = ++_continueProbeGen;
      const run = async () => {
        _continueProbeTimer = 0;
        if (generation !== _continueProbeGen || _continueActiveGameId !== expectedGameId) return;
        if (isRestrictedContext() || $('homeHero')?.hidden) return;
        const controller = new AbortController();
        _continueProbeController = controller;
        const statusLive = $('continueLiveStatus');
        const resumeSlot = $('continueResumeSlot');
        const bookmarkSlot = $('continueBookmarkSlot');
        const reminderBox = $('continueBookmarkReminder');
        const thumbImg = $('continueActiveThumb');
        const shouldProbeResume = item.playable && !item.running;
        try {
          const [resumeStatus, momentPayload] = await Promise.all([
            shouldProbeResume
              ? api(`/api/v2/resume/status?game_id=${encodeURIComponent(expectedGameId)}`, { signal: controller.signal }).catch(() => null)
              : Promise.resolve(null),
            item.momentId
              ? api(`/api/v2/moments?moment_id=${encodeURIComponent(item.momentId)}`, { signal: controller.signal }).catch(() => null)
              : Promise.resolve(null),
          ]);
          if (controller.signal.aborted || generation !== _continueProbeGen || _continueActiveGameId !== expectedGameId) return;
          if (isRestrictedContext() || $('homeHero')?.hidden) return;

          // Separate stable focus target for latest validated checkpoint (never mutates Play!)
          if (resumeSlot) {
            resumeSlot.innerHTML = '';
            if (isResumeCheckpointReady(resumeStatus)) {
              const btn = document.createElement('button');
              btn.type = 'button';
              btn.id = 'continueResumeBtn';
              btn.className = 'icon-button continue-resume-btn';
              const at = formatShortShelfDate(resumeStatus.state?.captured_at);
              btn.textContent = at ? t('continue.resume_checkpoint_at', { time: at }) : t('continue.resume_checkpoint');
              btn.onclick = () => launchResumeCheckpoint(item.game, resumeStatus, btn);
              resumeSlot.appendChild(btn);
              if (statusLive) statusLive.textContent = t('continue.status_ready');
            }
          }

          // Bookmark reminder, approved Moment thumbnail, and separate Load bookmark button
          const momentItem = momentPayload?.item || null;
          if (momentItem && thumbImg instanceof HTMLImageElement) {
            // FE-62: only a real screenshot index may replace the cover; a
            // note-only bookmark stores `screenshot_index: null`.
            const sIdx = momentScreenshotIndex(momentItem);
            if (sIdx !== null) {
              const fallbackSrc = thumbImg.src;
              thumbImg.onerror = () => { thumbImg.onerror = null; thumbImg.src = fallbackSrc; };
              thumbImg.src = media(item.game, 'screenshot', sIdx);
            }
          }

          if (reminderBox) {
            const parts = [];
            if (momentItem?.note) {
              parts.push(`<p class="continue-reminder-text">${escapeHtml(momentItem.note)}</p>`);
            }
            if (momentItem?.resume_state && !isBookmarkSnapshotLoadable({ momentPayload, resumeStatus })) {
              parts.push(`<p class="continue-notice">${escapeHtml(t('continue.snapshot_unavailable'))}</p>`);
            }
            if (parts.length) {
              reminderBox.innerHTML = parts.join('');
              reminderBox.hidden = false;
            }
          }

          if (bookmarkSlot) {
            bookmarkSlot.innerHTML = '';
            if (momentItem && isBookmarkSnapshotLoadable({ momentPayload, resumeStatus }) && !item.running) {
              const btn = document.createElement('button');
              btn.type = 'button';
              btn.id = 'continueBookmarkBtn';
              btn.className = 'icon-button continue-bookmark-btn';
              const at = formatShortShelfDate(momentItem.resume_state?.captured_at || momentItem.created_at);
              btn.textContent = at ? t('continue.load_bookmark_at', { time: at }) : t('continue.load_bookmark');
              btn.onclick = () => launchBookmarkSnapshot(item.game, momentItem, resumeStatus, btn);
              bookmarkSlot.appendChild(btn);
            }
          }
        } catch (error) {
          if (error?.name === 'AbortError' || controller.signal.aborted) return;
        }
      };
      if (immediate) run();
      else _continueProbeTimer = setTimeout(run, 80);
    }

    function renderHomeHero() {
      const host = $('homeHero');
      if (!host) return;
      let dismissed = false;
      try { dismissed = sessionStorage.getItem(HERO_DISMISSED_KEY) === '1'; } catch {}
      const derived = getDerivedContinueShelf({ isBigBox: false });
      const items = derived.items.filter(entry => entry.game && !entry.game.hidden);
      const show = shouldShowDesktopContinueShelf({
        dismissed,
        gamesCount: AppState.games.length,
        itemsCount: items.length,
        restricted: derived.restricted,
        view: $('view')?.value || 'all',
        platform: AppState.platform,
        platformCategory: AppState.platformCategory,
        activePlaylist: AppState.activePlaylist,
        activeFilterPreset: AppState.activeFilterPreset,
        bulkMode: AppState.bulkMode,
        searchQuery: $('sidebarSearch')?.value || '',
        esrbFilter: $('esrbFilter')?.value || '',
        sourceFilter: $('sourceFilter')?.value || '',
        explorerRules: AppState.explorerRules,
        smartFilterRules: AppState.smartFilterRules,
        filterExclusions: AppState.filterExclusions,
        importBatchId: AppState.importBatchId,
        isTrash: isTrashView(),
      });
      if (!show) {
        abortContinueProbes();
        host.hidden = true;
        if (host.innerHTML) host.innerHTML = '';
        _continueLastRenderKey = '';
        return;
      }

      const activeEl = document.activeElement;
      const hadFocusInHero = Boolean(activeEl && host.contains(activeEl));
      let focusRestore = null;
      if (hadFocusInHero) {
        if (activeEl.id === 'continuePrev' || activeEl.id === 'continueNext' || activeEl.id === 'homeHeroPlay') {
          focusRestore = { kind: 'id', value: activeEl.id };
        } else if (activeEl.dataset?.continueId) {
          focusRestore = { kind: 'tile', value: activeEl.dataset.continueId };
        }
      }

      if (!items.some(entry => entry.gameId === _continueActiveGameId)) {
        _continueActiveGameId = items[0].gameId;
      }
      const activeIdx = Math.max(0, items.findIndex(entry => entry.gameId === _continueActiveGameId));
      const active = items[activeIdx];
      const renderKey = [
        _continueLocaleGen,
        getLocale(),
        t('continue.title'),
        derived.revision,
        derived.hideRecency ? '1' : '0',
        derived.serverSupportsPins ? '1' : '0',
        active.gameId,
        items.map(it => `${it.gameId}:${it.pinned ? 1 : 0}:${it.momentId}:${it.momentMissing ? 1 : 0}:${it.action}`).join('|'),
      ].join('::');
      if (!host.hidden && renderKey === _continueLastRenderKey) return;
      _continueLastRenderKey = renderKey;
      host.hidden = false;

      const game = active.game;
      const sourceLabel = shelfSourceLabel(game);
      const dateText = !derived.hideRecency && game.last_played ? formatShortShelfDate(game.last_played) : '';
      const metaParts = [game.platform || '', sourceLabel, dateText].filter(Boolean);
      const single = items.length === 1;
      const primaryClass = active.action === 'play' ? 'play' : 'icon-button continue-remedy-btn';
      const primaryLabel = shelfPrimaryLabel(active.action);

      const otherWaysItems = [
        `<button type="button" class="icon-button" id="continueDetailsBtn">${escapeHtml(t('continue.details'))}</button>`,
        derived.serverSupportsPins
          ? `<button type="button" class="icon-button" id="continuePinToggleBtn">${escapeHtml(active.pinned ? t('continue.unpin') : t('continue.pin'))}</button>`
          : '',
        `<button type="button" class="icon-button" id="continueMomentsBtn">${escapeHtml(t('continue.manage_moments'))}</button>`,
        AppState.appSettings?.save_management_enabled !== false
          ? `<button type="button" class="icon-button" id="continueSaveHistoryBtn">${escapeHtml(t('continue.save_history'))}</button>`
          : '',
        ...(game.versions || []).map((v, idx) => `<button type="button" class="icon-button" data-continue-version="${idx}">${escapeHtml(v.name || `Version ${idx + 1}`)}</button>`),
      ].filter(Boolean).join('');

      const stripCards = !single ? `<div class="continue-strip-list" role="list" aria-label="${escapeHtml(t('continue.title'))}">${items.map((entry, idx) => {
        const g = entry.game;
        const isCurrent = entry.gameId === active.gameId;
        return `<button type="button" class="continue-tile${isCurrent ? ' is-active' : ''}" data-continue-id="${escapeHtml(entry.gameId)}" aria-current="${isCurrent ? 'true' : 'false'}" role="listitem">
          <span class="continue-tile-thumb">${g.has_cover ? `<img src="${coverSource(g)}" alt="" loading="lazy" decoding="async">` : `<span class="continue-tile-fallback">${escapeHtml(g.name || '')}</span>`}</span>
          <span class="continue-tile-copy">
            <span class="continue-tile-name">${escapeHtml(g.name || '')}</span>
            <span class="continue-tile-meta">${escapeHtml([g.platform || '', entry.pinned ? t('continue.pinned') : ''].filter(Boolean).join(' · '))}</span>
          </span>
        </button>`;
      }).join('')}</div>` : '';

      const pagerControls = !single ? `<div class="continue-pager">
        <button type="button" class="icon-button continue-nav-btn" id="continuePrev" aria-label="${escapeHtml(t('continue.prev'))}">‹</button>
        <span class="continue-position" id="continuePosition">${escapeHtml(t('continue.position', { index: activeIdx + 1, total: items.length }))}</span>
        <button type="button" class="icon-button continue-nav-btn" id="continueNext" aria-label="${escapeHtml(t('continue.next'))}">›</button>
      </div>` : '';

      host.innerHTML = `<article class="home-hero-card continue-shelf${single ? ' continue-shelf--single' : ''}" data-active-game-id="${escapeHtml(active.gameId)}">
        <div class="continue-shelf-top">
          <div class="continue-shelf-head">
            <p class="home-hero-kicker">${escapeHtml(t('continue.title'))}</p>
            ${pagerControls}
          </div>
          <button type="button" class="icon-button home-hero-dismiss" id="homeHeroDismiss" aria-label="${escapeHtml(t('continue.dismiss'))}" title="${escapeHtml(t('continue.dismiss'))}">×</button>
        </div>
        <div class="continue-active-row">
          <div class="continue-active-cover">${game.has_cover ? `<img id="continueActiveThumb" src="${coverSource(game)}" alt="" decoding="async">` : `<div class="cover-title">${escapeHtml(game.name || '')}</div>`}</div>
          <div class="home-hero-copy continue-active-copy">
            <div class="continue-title-line">
              <h2>${escapeHtml(game.name || '')}</h2>
              ${active.pinned ? `<span class="continue-pin-badge">${escapeHtml(t('continue.pinned'))}</span>` : ''}
            </div>
            ${metaParts.length ? `<p class="continue-meta-line">${escapeHtml(metaParts.join(' · '))}</p>` : ''}
            ${active.momentMissing ? `<p class="continue-notice">${escapeHtml(t('continue.bookmark_unavailable'))}</p>` : ''}
            <div class="continue-reminder-box" id="continueBookmarkReminder" hidden></div>
            <div class="home-hero-actions continue-active-actions">
              <button type="button" class="${primaryClass}" id="homeHeroPlay">${escapeHtml(primaryLabel)}</button>
              <span class="continue-action-slot" id="continueResumeSlot"></span>
              <span class="continue-action-slot" id="continueBookmarkSlot"></span>
              <details class="continue-other-ways" id="continueOtherWays">
                <summary class="icon-button">${escapeHtml(t('continue.other_ways'))}</summary>
                <div class="continue-other-ways-menu">${otherWaysItems}</div>
              </details>
            </div>
            <span class="visually-hidden" id="continueLiveStatus" role="status" aria-live="polite"></span>
          </div>
        </div>
        ${stripCards}
      </article>`;

      if (game.has_background) {
        host.querySelector('.home-hero-card')?.style.setProperty('--hero-art', `url('${media(game, 'background')}')`);
      }

      const selectActiveIndex = (nextIndex, focusSelector = null) => {
        const clamped = (nextIndex + items.length) % items.length;
        _continueActiveGameId = items[clamped].gameId;
        _continueLastRenderKey = '';
        renderHomeHero();
        if (focusSelector) {
          const target = host.querySelector(focusSelector);
          if (target instanceof HTMLElement) target.focus({ preventScroll: true });
        }
      };

      $('homeHeroPlay').onclick = () => runShelfPrimaryAction(active, $('homeHeroPlay'));
      $('homeHeroDismiss').onclick = () => {
        try { sessionStorage.setItem(HERO_DISMISSED_KEY, '1'); } catch {}
        abortContinueProbes();
        host.hidden = true;
        host.innerHTML = '';
        _continueLastRenderKey = '';
      };
      if ($('continuePrev')) $('continuePrev').onclick = () => selectActiveIndex(activeIdx - 1, '#continuePrev');
      if ($('continueNext')) $('continueNext').onclick = () => selectActiveIndex(activeIdx + 1, '#continueNext');
      host.querySelectorAll('[data-continue-id]').forEach(btn => {
        btn.onclick = () => {
          const gid = btn.dataset.continueId;
          if (!gid || gid === _continueActiveGameId) return;
          _continueActiveGameId = gid;
          _continueLastRenderKey = '';
          renderHomeHero();
          const nextTile = [...host.querySelectorAll('[data-continue-id]')]
            .find(el => el.dataset.continueId === gid);
          if (nextTile instanceof HTMLElement) nextTile.focus({ preventScroll: true });
        };
      });
      if (focusRestore && !host.contains(document.activeElement)) {
        if (focusRestore.kind === 'id') {
          $(focusRestore.value)?.focus({ preventScroll: true });
        } else if (focusRestore.kind === 'tile') {
          const tile = [...host.querySelectorAll('[data-continue-id]')]
            .find(el => el.dataset.continueId === focusRestore.value);
          (tile || $('homeHeroPlay'))?.focus({ preventScroll: true });
        }
      }
      if ($('continueDetailsBtn')) $('continueDetailsBtn').onclick = () => selectGame(game.id);
      if ($('continuePinToggleBtn')) $('continuePinToggleBtn').onclick = () => {
        if (active.pinned) unpinGameFromContinue({ gameId: active.gameId });
        else pinGameToContinue({ gameId: active.gameId });
      };
      if ($('continueMomentsBtn')) $('continueMomentsBtn').onclick = () => {
        selectGame(game.id);
        setTimeout(() => document.getElementById('momentsTab')?.click(), 0);
      };
      if ($('continueSaveHistoryBtn')) $('continueSaveHistoryBtn').onclick = () => openSaveHistory(game.id, { gameId: game.game_id, tab: 'vault' });
      host.querySelectorAll('[data-continue-version]').forEach(btn => {
        btn.onclick = () => launchExtra(game.id, 'versions', Number(btn.dataset.continueVersion));
      });

      scheduleContinueSettledProbe(active, { immediate: single });
    }

    function updateDetailsPinButton(game) {
      const btn = $('pinContinueButton');
      if (!btn || !game?.game_id) return;
      const pinned = isGamePinned(game.game_id);
      btn.textContent = pinned ? t('continue.unpin') : t('continue.pin');
      btn.setAttribute('aria-pressed', String(pinned));
    }

    document.addEventListener('app:palette-show-continue', () => {
      try { sessionStorage.removeItem(HERO_DISMISSED_KEY); } catch {}
      if ($('view') && $('view').value !== 'all') $('view').value = 'all';
      AppState.platform = 'all';
      AppState.platformCategory = 'all';
      AppState.activePlaylist = '';
      AppState.activeFilterPreset = '';
      AppState.bulkMode = false;
      if ($('sidebarSearch')) $('sidebarSearch').value = '';
      if ($('esrbFilter')) $('esrbFilter').value = '';
      if ($('sourceFilter')) $('sourceFilter').value = '';
      AppState.explorerRules = {};
      AppState.smartFilterRules = {};
      AppState.filterExclusions = {};
      AppState.importBatchId = '';
      invalidateContinueShelfCache();
      render();
      const playBtn = $('homeHeroPlay');
      if (playBtn) playBtn.focus();
    });
    const ONBOARDING_DISMISSED_KEY = 'openbox.onboarding.dismissed';
    function onboardingDismissed() {
      if (AppState.onboardingDismissed) return true;
      try { return localStorage.getItem(ONBOARDING_DISMISSED_KEY) === '1'; } catch { return false; }
    }
    function renderOnboardingCard() {
      const hasGames = AppState.games.length > 0;
      const hasArtwork = AppState.games.some(game => game.has_cover || game.cover);
      const hasPlayed = AppState.games.some(game => Number(game.play_count) > 0 || game.last_played);
      if (!hasGames) {
        return `<div class="detail-empty onboarding-empty">
      <p class="onboarding-kicker">${escapeHtml(t('onboarding.kicker'))}</p>
      <h2>${escapeHtml(t('onboarding.empty_title'))}</h2>
      <p>${escapeHtml(t('onboarding.empty_body'))}</p>
      <div class="extras"><button type="button" class="primary" id="onboardingAdd">${escapeHtml(t('onboarding.add_cta'))}</button>
      <button type="button" class="icon-button" id="onboardingSetup">${escapeHtml(t('onboarding.setup_cta'))}</button></div>
    </div>`;
      }
      const done = [hasGames, hasArtwork, hasPlayed].filter(Boolean).length;
      if (onboardingDismissed() || done === 3) return `<div class="detail-empty">${escapeHtml(t('library.select_game_prompt'))}<span class="detail-empty-hint">${escapeHtml(t('library.select_game_hint'))}</span></div>`;
      return `<div class="detail-empty onboarding-card">
    <p class="onboarding-kicker">${escapeHtml(t('onboarding.kicker'))}</p>
    <h2>${escapeHtml(t('onboarding.title'))}</h2>
    <p>${escapeHtml(t('onboarding.body'))}</p>
    <p class="onboarding-progress">${escapeHtml(t('onboarding.progress',{done,total:3}))}</p>
    <ol class="onboarding-list">
      <li class="${hasGames?'done':''}"><span class="onboarding-check">${hasGames?'✓':'1'}</span>${escapeHtml(t(hasGames?'onboarding.add_games_done':'onboarding.add_games'))}</li>
      <li class="${hasArtwork?'done':''}"><span class="onboarding-check">${hasArtwork?'✓':'2'}</span>${escapeHtml(t(hasArtwork?'onboarding.artwork_done':'onboarding.artwork'))}</li>
      <li class="${hasPlayed?'done':''}"><span class="onboarding-check">${hasPlayed?'✓':'3'}</span>${escapeHtml(t(hasPlayed?'onboarding.play_done':'onboarding.play'))}</li>
    </ol>
    <div class="extras"><button type="button" class="primary" id="onboardingAdd">${escapeHtml(t('onboarding.add_cta'))}</button>
    <button type="button" class="icon-button" id="onboardingSetup">${escapeHtml(t('onboarding.setup_cta'))}</button></div>
    <button type="button" class="onboarding-dismiss" id="onboardingDismiss">${escapeHtml(t('onboarding.dismiss'))}</button>
  </div>`;
    }
    function bindOnboarding() {
      const add = $('onboardingAdd');
      if (add) add.onclick = () => openGameDialog();
      const setup = $('onboardingSetup');
      if (setup) setup.onclick = () => openSetupCenter();
      const dismiss = $('onboardingDismiss');
      if (dismiss) dismiss.onclick = () => {
        AppState.onboardingDismissed = true;
        try { localStorage.setItem(ONBOARDING_DISMISSED_KEY, '1'); } catch {}
        renderDetails();
      };
    }
    function detailsResizeHandleMarkup() {
      return `<div class="details-resize-handle" id="detailsResizeHandle" role="separator" aria-orientation="vertical" aria-label="${escapeHtml(t('library.resize_details'))}" tabindex="0"></div>`;
    }
    function presentFact(label, value) {
      if (value == null) return '';
      const text = String(value).trim();
      if (!text || text === '-') return '';
      return fact(label, value);
    }
    function renderDetails() {
      const game = AppState.games.find(item => item.id === AppState.selectedId);
      // FE-67 / FE-63: rebuilding the pane invalidates any in-flight high score
      // or platform documents fetch for the previous selection.
      highscoreGen += 1;
      platformDetailsGen += 1;
      applyMoodForGame(game).catch(() => {});
      if (!game && (AppState.platform !== 'all' || AppState.platformCategory !== 'all' || AppState.activePlaylist)) {
        if (AppState.activePlaylist) renderCollectionDetails(AppState.activePlaylist, visibleGames(), 'Playlist');
        else if (AppState.platformCategory !== 'all') renderCollectionDetails(AppState.platformCategory, AppState.games.filter(item => platformCategoryFor(item) === AppState.platformCategory), 'Category');
        else renderPlatformDetails(AppState.platform);
        applyDetailsLayout();
        return;
      }
      if (!game) {
        const pane = gridPane();
        if (pane && detailSheetScrollTop) pane.scrollTop = detailSheetScrollTop;
        $('details').innerHTML = detailsResizeHandleMarkup() + renderOnboardingCard();
        bindDetailsResize();
        bindOnboarding();
        applyDetailsLayout();
        return;
      }
      const applications = game.applications || [];
      const versions = game.versions || [];
      const documents = game.documents || [];
      const screenshots = game.available_screenshots || [];
      const savePaths = game.save_paths || [];
      const heroStyle = game.has_background ? `style="background-image:url('${media(game,'background')}')"` : '';
      const shelfEntry = Boolean(game.manual_entry);
      const priceCents = Number.isInteger(game.price_paid_cents) ? game.price_paid_cents : null;
      const priceCurrency = game.price_currency || AppState.appSettings.currency || 'USD';
      const playedHours = Number(game.total_playtime_seconds || game.playtime_seconds || 0) / 3600;
      const costPerHour = priceCents > 0 && playedHours >= (1 / 60) ? Math.round(priceCents / playedHours) : null;
      const infoFacts = [
        presentFact('Release date', game.year),
        presentFact('Developer', game.developer),
        presentFact('Publisher', game.publisher),
        presentFact('ESRB', game.esrb),
        presentFact('Source', game.source),
        presentFact('Category', platformCategoryFor(game)),
        ...Object.entries(game.custom_fields || {}).map(([key, value]) => presentFact(key, value)),
        presentFact('Max players', game.max_players),
        presentFact('Controller support', game.controller_support),
        presentFact('Disc count', game.disc_count),
        Number(game.playtime_seconds) > 0 ? presentFact('Play time', duration(game.playtime_seconds)) : '',
        game.time_to_beat_hours != null && game.time_to_beat_hours !== '' ? presentFact('Time to beat', `${game.time_to_beat_hours} h`) : '',
        Number(game.play_count) > 0 ? presentFact('Launches', game.play_count) : '',
        presentFact('Last played', game.last_played ? game.last_played.replace('T', ' ') : ''),
        presentFact('Progress', game.progress),
        game.rating ? presentFact('Rating', `${game.rating} / 5`) : '',
        presentFact('Region', game.region),
        presentFact('Play mode', game.play_mode),
        presentFact('Wikipedia', game.wikipedia_url),
        presentFact('Video URL', game.video_url),
        (() => { const links = gameLinks(game); return links ? `<div class="fact"><small>Links</small><span>${links}</span></div>` : ''; })(),
      ].filter(Boolean).join('');
      const backlogFacts = [
        game.user_rating ? presentFact(t('backlog.my_rating'), `${game.user_rating} / 5`) : '',
        Number(game.manual_playtime_seconds) > 0 ? presentFact(t('backlog.manual_time'), duration(game.manual_playtime_seconds)) : '',
        priceCents != null ? presentFact(t('price.paid'), formatMoney(priceCents, priceCurrency)) : '',
        costPerHour != null ? presentFact(t('price.cost_per_hour'), formatMoney(costPerHour, priceCurrency)) : '',
      ].filter(Boolean).join('');
      $('details').innerHTML = `${detailsResizeHandleMarkup()}<div class="hero motion-enter" ${heroStyle}><button type="button" class="detail-close-btn" id="closeDetailsButton" aria-label="${escapeHtml(t('library.close_details'))}" title="${escapeHtml(t('library.close_details'))}">×</button><div class="hero-copy"><div class="hero-kicker">${escapeHtml(game.platform || 'Unspecified platform')}</div><h2>${escapeHtml(game.name)}</h2></div></div>
        <div class="detail-body">
          <div class="detail-tabs" role="tablist" aria-label="${escapeHtml(t('moments.detail_tabs'))}"><button type="button" class="detail-tab active" id="detailsOverviewTab" role="tab" aria-selected="true" aria-controls="detailsOverview">${escapeHtml(t('moments.overview'))}</button><button type="button" class="detail-tab" id="momentsTab" role="tab" aria-selected="false" aria-controls="detailsMoments">${escapeHtml(t('moments.tab'))}${game.moments_count ? ` <span class="tab-count">${escapeHtml(String(game.moments_count))}</span>` : ''}</button><button type="button" class="detail-tab" id="storyTab" role="tab" aria-selected="false" aria-controls="detailsStory">Story</button></div>
          <section class="detail-tab-panel" id="detailsOverview" role="tabpanel" aria-labelledby="detailsOverviewTab">
          <div class="detail-model">${renderCoverModel(game)}</div>
          <div class="rating"><strong>${game.favorite ? '★ Favorite' : game.rating ? `${game.rating} ★` : 'Library'}</strong><span>${escapeHtml(game.progress || game.genre || '')}</span><span class="badge-row">${renderBadges(game)}</span></div>
          <button class="play" id="playButton" ${shelfEntry ? '' : game.steam_installable ? '' : game.path_exists && game.store_installed !== false ? '' : game.gameyfin_id && !game.store_installed ? '' : 'disabled'}>${shelfEntry ? 'SET UP LAUNCH' : game.steam_installable ? '⬇ INSTALL' : game.gameyfin_id && !game.store_installed ? '⬇ INSTALL' : '▶ PLAY'}</button>
          <div class="extras">${game.steam_repairable ? '<button class="icon-button" id="steamRepair">Verify Steam files</button>' : ''}</div>
          <div class="detail-actions"><span id="resumeActionSlot" class="resume-action-slot"></span>${AppState.continueShelf && game.game_id ? `<button class="icon-button" id="pinContinueButton" aria-pressed="${isGamePinned(game.game_id) ? 'true' : 'false'}">${escapeHtml(isGamePinned(game.game_id) ? t('continue.unpin') : t('continue.pin'))}</button>` : ''}<button class="icon-button" id="favoriteButton">${game.favorite ? 'Remove favorite' : 'Add favorite'}</button><button class="icon-button" id="editButton">${shelfEntry ? 'Edit shelf entry' : 'Edit metadata'}</button>${shelfEntry ? '<button class="icon-button" id="convertShelfButton">Set up launch</button>' : ''}<button class="icon-button" id="databaseMetadataButton">Find metadata</button><button class="icon-button" id="dnaMoreLikeThis">${escapeHtml(t('dna.more_like_this'))}</button></div>
          <details class="detail-more-actions"><summary>${escapeHtml(t('library.more_actions'))}</summary><div class="detail-more-grid"><button class="icon-button" id="popoutDetailsButton">Pop out</button><button class="icon-button" id="sealMemoryButton">${escapeHtml(t('playerlog.seal_memory'))}</button>${game.steam_app_id ? `<button class="icon-button" id="steamMetadataButton">Use Steam data</button><button class="icon-button" id="watchDealsButton">${escapeHtml(t('deals.watch_for_deals'))}</button>` : ''}<button class="icon-button" id="captureScreenshot">Capture screenshot</button><button class="icon-button" id="downloadBezel">Download bezel</button>${game.gameyfin_id && game.store_installed ? '<button class="icon-button" id="uninstallGameyfin">Uninstall Gameyfin copy</button>' : ''}${game.path ? '<button class="icon-button" id="showInFolderButton">Show in folder</button>' : ''}<button class="icon-button danger-button" id="removeGameButton">Remove game</button></div></details>
          <div class="detail-card"><h3>Information</h3>${infoFacts ? `<div class="facts">${infoFacts}</div>` : ''}${game.description ? `<p class="description">${escapeHtml(game.description)}</p>` : ''}
          ${applications.length || versions.length || documents.length ? `<div class="extras">${applications.map((item,index) => `<button class="icon-button" data-extra="applications:${index}">App · ${escapeHtml(item.name)}</button>`).join('')}${versions.map((item,index) => `<button class="icon-button" data-extra="versions:${index}">Version · ${escapeHtml(item.name)}</button>`).join('')}${documents.map((item,index) => `<button class="icon-button" data-document="${index}">Read ${escapeHtml(item.name)}</button><button class="icon-button" data-extra="documents:${index}" aria-label="Open ${escapeHtml(item.name)} externally">↗</button>`).join('')}</div>` : ''}</div>
          ${game.has_video ? `<div class="detail-card"><h3>Video</h3><video class="media-player" controls preload="metadata" src="${media(game,'video')}"></video></div>` : ''}
          <div class="detail-card"><h3>${escapeHtml(t('backlog.section'))}</h3>${backlogFacts ? `<div class="facts">${backlogFacts}</div>` : ''}
          <div class="backlog-controls">
            <label class="field"><span>${escapeHtml(t('backlog.status'))}</span><select id="backlogProgress">
              <option value=""${game.progress ? '' : ' selected'}>${escapeHtml(t('backlog.unplayed'))}</option>
              ${['Playing','Paused','Beaten','Completed','Mastered','Abandoned'].map(status => `<option${status === game.progress ? ' selected' : ''}>${status}</option>`).join('')}
            </select></label>
            <div class="star-widget" data-star-detail="${game.id}" role="radiogroup" aria-label="${escapeHtml(t('backlog.my_rating'))}">${[1,2,3,4,5].map(n => `<button type="button" class="star${n <= (game.user_rating || 0) ? ' on' : ''}" data-star="${n}" aria-label="${n} ${escapeHtml(t('backlog.stars'))}">★</button>`).join('')}</div>
            <button class="icon-button" id="logPlaytimeButton">${escapeHtml(t('backlog.log_playtime'))}</button>
          </div>
          ${(game.manual_sessions || []).map((entry, index) => `<div class="backlog-row"><span class="grow">${escapeHtml(entry.date || '')} · ${escapeHtml(duration(entry.seconds || 0))}${entry.note ? ` — ${escapeHtml(entry.note)}` : ''}</span><button class="icon-button" data-session-edit="${index}">${escapeHtml(t('backlog.edit'))}</button><button class="icon-button" data-session-delete="${index}">${escapeHtml(t('backlog.delete'))}</button></div>`).join('')}
          <div class="backlog-controls"><strong>${escapeHtml(t('backlog.notes'))}</strong><button class="icon-button" id="addNoteButton">${escapeHtml(t('backlog.add_note'))}</button></div>
          ${(game.notes || []).map((entry, index) => `<div class="backlog-row"><span class="grow">${entry.ts ? `<small>${escapeHtml(entry.ts)}</small> ` : ''}${escapeHtml(entry.text || '')}</span><button class="icon-button" data-note-edit="${index}">${escapeHtml(t('backlog.edit'))}</button><button class="icon-button" data-note-delete="${index}">${escapeHtml(t('backlog.delete'))}</button></div>`).join('')}
          </div>
          ${game.has_music ? `<div class="detail-card"><h3>Music</h3><audio class="media-player" controls preload="metadata" src="${media(game,'music')}"></audio></div>` : ''}
          ${screenshots.length ? `<div class="detail-card"><h3>Screenshots</h3><div class="screenshot-grid">${screenshots.map(index => `<button data-screenshot="${index}" aria-label="Open screenshot ${index + 1}"><img src="${media(game,'screenshot',index)}" alt="" loading="lazy" decoding="async"></button>`).join('')}</div></div>` : ''}
          ${renderArtwork(game)}
          <div class="detail-card"><h3>Related Games</h3><div class="related-grid" id="relatedGames"><span class="description">Finding matches...</span></div></div>
          <div class="detail-card"><h3>Achievements</h3><div id="achievementContent"></div><div class="extras">${game.steam_app_id ? '<button class="icon-button" id="downloadTrailer">Download Steam trailer</button>' : ''}${game.heroic_app_id ? '<button class="icon-button" id="downloadGogMedia">Download GOG media</button>' : ''}${AppState.raConfigured || game.ra_game_id ? '<button class="icon-button" id="loadAchievements">Match ROM / load RetroAchievements</button>' : ''}</div></div>
          ${game.platform === 'Arcade' || game.rom_name ? `<div class="detail-card"><h3>High scores</h3><div class="extras"><button class="icon-button" id="loadHighscores">Show table</button><button class="icon-button" id="exportHighscores">Export high scores</button><button class="icon-button" id="importHighscores">Import high scores</button></div><div class="description" id="highscoreTable">Parse MAME .hi files with hi2txt.</div></div>` : ''}
          <details class="detail-card detail-collapsible"${savePaths.length ? ' open' : ''}><summary><span class="detail-card-heading">Save management</span><span class="detail-summary-meta">${savePaths.length ? `${savePaths.length} location${savePaths.length === 1 ? '' : 's'}` : 'Not configured'}</span></summary><div class="detail-collapsible-body"><div class="extras"><button class="icon-button" id="discoverSaves">Discover locations</button>${savePaths.length ? '<button class="icon-button" id="backupSaves">Back up now</button>' : ''}<button class="icon-button" id="saveHistory">Version history</button><button class="icon-button" id="ludusaviBackup">Ludusavi backup</button><button class="icon-button" id="ludusaviRestore">Ludusavi restore</button>${AppState.appSettings.save_tools?.hoard ? '<button class="icon-button" id="hoardBackup">Hoard backup</button>' : ''}</div><div class="description" id="saveVaultSummary"></div><label class="field"><span>State slot</span><input id="resumeSlot" maxlength="32" pattern="[A-Za-z0-9_-]{1,32}" placeholder="Default slot" value="${escapeHtml(game.resume_slot || '')}"></label><div class="description" id="saveDiscovery">${savePaths.length ? `${savePaths.length} configured location${savePaths.length === 1 ? '' : 's'}` : 'No save location configured.'}${AppState.appSettings.save_tools?.ludusavi ? ' · Ludusavi detected' : ' · Install ludusavi for automatic save discovery'}</div><div class="extras" id="saveBackups"></div></div></details>
          <details class="detail-card doctor-card detail-collapsible" id="doctorCard"><summary><span class="detail-card-heading">Launch check</span><span class="detail-summary-meta" id="doctorStatusChip">Checking…</span></summary><div class="detail-collapsible-body"><div id="doctorChecks" class="description">Checking whether this game can launch…</div></div></details>
          </section><section class="detail-tab-panel" id="detailsMoments" role="tabpanel" aria-labelledby="momentsTab" hidden><div id="momentsPanel"></div></section><section class="detail-tab-panel" id="detailsStory" role="tabpanel" aria-labelledby="storyTab" hidden><div id="storyPanel"></div></section>
        </div>`;
      bindDetailsResize();
      if ($('closeDetailsButton')) $('closeDetailsButton').onclick = () => {
        AppState.selectedId = null;
        render();
      };
      bindCoverModel($('details'));
      if (AppState.appSettings.save_management_enabled === false) $('discoverSaves')?.closest('.detail-card')?.remove();
      const overviewTab = $('detailsOverviewTab');
      const momentsTab = $('momentsTab');
      const storyTab = $('storyTab');
      const detailTabs = {overview: [overviewTab, $('detailsOverview')], moments: [momentsTab, $('detailsMoments')], story: [storyTab, $('detailsStory')]};
      const selectDetailTab = tab => {
        Object.entries(detailTabs).forEach(([name, [tabEl, panel]]) => {
          const active = name === tab;
          tabEl?.classList.toggle('active', active);
          tabEl?.setAttribute('aria-selected', String(active));
          panel?.toggleAttribute('hidden', !active);
        });
        if (tab === 'moments') mountMomentsPanel(game, $('momentsPanel'));
        if (tab === 'story') mountStoryPanel(game, $('storyPanel'));
      };
      overviewTab?.addEventListener('click', () => selectDetailTab('overview'));
      momentsTab?.addEventListener('click', () => selectDetailTab('moments'));
      storyTab?.addEventListener('click', () => selectDetailTab('story'));
      if ($('popoutDetailsButton')) $('popoutDetailsButton').onclick = () => openDetailsPopup(game.game_id || game.id);
      mountResumeAffordance(game, $('resumeActionSlot'));
      $('playButton').onclick = async () => {
        if (shelfEntry) {
          try {
            if (await convertShelfEntry(game)) {
              await refresh();
              AppState.selectedId = game.id;
              renderDetails();
              notify(t('notify.library.shelf_ready'));
            }
          } catch(error) { notify(error.message); }
          return;
        }
        if (game.steam_installable) {
          try { await api('/api/game/store-action', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, action: 'install' }) }); notify(t('notify.app.steam_install_queued')); }
          catch (error) { notify(error.message); }
        } else if (game.gameyfin_id && !game.store_installed) installGameyfin(game);
        else launch(game.id, $('playButton'));
      };
      if ($('steamRepair')) $('steamRepair').onclick = async () => {
        try { await api('/api/game/store-action', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, action: 'repair' }) }); notify(t('notify.app.steam_verify_queued')); }
        catch (error) { notify(error.message); }
      };
      $('favoriteButton').onclick = () => favorite(game.id);
      if ($('pinContinueButton')) $('pinContinueButton').onclick = () => {
        if (isGamePinned(game.game_id)) unpinGameFromContinue({ gameId: game.game_id });
        else pinGameToContinue({ gameId: game.game_id });
      };
      $('editButton').onclick = () => openGameDialog(game);
      wireBacklogControls(game);
      if ($('convertShelfButton')) $('convertShelfButton').onclick = () => $('playButton').click();
      $('databaseMetadataButton').onclick = () => openMetadata(game);
      if ($('dnaMoreLikeThis')) $('dnaMoreLikeThis').onclick = () => dnaMoreLikeThis(game.name);
      if ($('sealMemoryButton')) $('sealMemoryButton').onclick = () => openSealCapsuleDialog({ gameId: game.game_id || '', gameName: game.name || '' });
      if ($('steamMetadataButton')) $('steamMetadataButton').onclick = () => steamMetadata(game.id);
      if ($('watchDealsButton')) $('watchDealsButton').onclick = () => watchSteamAppFromGame(game);
      if ($('captureScreenshot')) $('captureScreenshot').onclick = () => captureScreenshot(game.id);
      if ($('downloadBezel')) $('downloadBezel').onclick = () => downloadBezel(game.platform);
      if ($('uninstallGameyfin')) $('uninstallGameyfin').onclick = () => uninstallGameyfin(game);
      if ($('exportHighscores')) $('exportHighscores').onclick = async () => { try { const result = await api('/api/highscores/export',{method:'POST',body:JSON.stringify({id:game.id})}); notify(t('notify.library.high_scores_exported', {count: result.files.length})); } catch(error) { notify(error.message); } };
      // FE-67: the table is fetched per game, so select another game mid-fetch and
      // the slow answer used to paint (and toast) the previous game's scores.
      if ($('loadHighscores')) $('loadHighscores').onclick = async () => {
        const requestGen = ++highscoreGen;
        const target = game.id;
        try {
          const result = await api(`/api/v2/highscores/table?id=${target}`);
          if (requestGen !== highscoreGen) return;
          $('highscoreTable').innerHTML = result.parsed ? `<input type="search" id="highscoreSearch" placeholder="Search scores" aria-label="Search scores"><table><thead><tr><th>Rank</th><th>Score</th><th>Name</th></tr></thead><tbody>${result.scores.map(row => `<tr><td>${escapeHtml(String(row.rank ?? ''))}</td><td>${escapeHtml(String(row.score ?? ''))}</td><td>${escapeHtml(row.name || '')}</td></tr>`).join('')}</tbody></table>` : escapeHtml(result.message || 'Not parsed (install hi2txt).');
          if ($('highscoreSearch')) $('highscoreSearch').oninput = () => { const query = $('highscoreSearch').value.trim().toLowerCase(); document.querySelectorAll('#highscoreTable tbody tr').forEach(row => { row.hidden = Boolean(query) && !row.textContent.toLowerCase().includes(query); }); };
        } catch(error) { if (requestGen === highscoreGen) notify(error.message); }
      };
      if ($('importHighscores')) $('importHighscores').onclick = async () => { const path = await nativePickFolder('Choose a MAME high score folder'); if (!path) return; try { const result = await api('/api/highscores/import',{method:'POST',body:JSON.stringify({id:game.id,path})}); notify(`${result.restored.length} high score file(s) imported`); } catch(error) { notify(error.message); } };
      if ($('showInFolderButton')) $('showInFolderButton').onclick = () => nativeReveal(game.path);
      $('removeGameButton').onclick = () => removeGame(game.id,game.name);
      document.querySelectorAll('[data-extra]').forEach(button => button.onclick = () => {
        const [kind,index] = button.dataset.extra.split(':');
        launchExtra(game.id,kind,Number(index));
      });
      document.querySelectorAll('[data-screenshot]').forEach(button => button.onclick = () => openLightbox(game, 'screenshot', Number(button.dataset.screenshot), { fullscreen: true }));
      document.querySelectorAll('[data-artwork]').forEach(button => button.onclick = () => openLightbox(game, button.dataset.artwork, 0, { fullscreen: true }));
      document.querySelectorAll('[data-manual]').forEach(button => button.onclick = () => openManualReader(game));
      document.querySelectorAll('[data-manual-tile]').forEach(button => button.onclick = () => openManualReader(game));
      document.querySelectorAll('[data-document]').forEach(button => button.onclick = () => openReader(game, Number(button.dataset.document)));
      if ($('achievementContent')) renderAchievementTabs($('achievementContent'), game);
      if ($('loadAchievements')) $('loadAchievements').onclick = () => loadAchievements(game.id);
      if ($('downloadTrailer')) $('downloadTrailer').onclick = async () => { try { await api('/api/metadata/trailer',{method:'POST',body:JSON.stringify({id:game.id,game_id:game.game_id})}); await refresh(); renderDetails(); notify(t('notify.library.steam_trailer_downloaded')); } catch(error) { notify(error.message); } };
      if ($('downloadGogMedia')) $('downloadGogMedia').onclick = async () => { try { await api('/api/metadata/gog',{method:'POST',body:JSON.stringify({id:game.id,game_id:game.game_id})}); await refresh(); renderDetails(); notify(t('notify.library.gog_media_downloaded')); } catch(error) { notify(error.message); } };
      if ($('backupSaves')) {
        $('backupSaves').onclick = () => backupSaves(game.id);
        loadBackups(game.id);
      }
      if ($('saveHistory')) $('saveHistory').onclick = () => openSaveHistory(game.id);
      if ($('saveVaultSummary') && AppState.appSettings.save_management_enabled !== false) {
        renderVaultSummaryBadge($('saveVaultSummary'), game.id);
      }
      if ($('ludusaviBackup')) $('ludusaviBackup').onclick = () => ludusaviAction(game.id, 'backup');
      if ($('ludusaviRestore')) $('ludusaviRestore').onclick = () => ludusaviAction(game.id, 'restore');
      if ($('hoardBackup')) $('hoardBackup').onclick = () => hoardAction(game.id, 'backup');
      if ($('discoverSaves')) $('discoverSaves').onclick = () => discoverSaves(game.id);
      if ($('resumeSlot')) $('resumeSlot').onchange = async event => {
        try {
          const result = await api('/api/v2/resume/slot', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, slot: event.target.value.trim() }) });
          game.resume_slot = result.slot || '';
          event.target.value = game.resume_slot;
          notify(t('notify.library.resume_slot_saved'));
        } catch (error) {
          event.target.value = game.resume_slot || '';
          notify(error.message);
        }
      };
      const detailsController = beginDetailsRequest();
      loadRelated(game.id, detailsController);
      loadDoctor(game, detailsController);
    }
    // F5: every renderDetails() fired a preflight and a related-games request,
    // and neither had a sequence guard nor an AbortSignal. Holding the down arrow
    // through 15 games issued 30 requests, and whichever resolved last painted
    // into whichever pane was on screen -- so game #3's preflight could show
    // "Ready to launch ✓" on game #15, and a 404 on #5 showed its error in #15's
    // Related panel. One controller per selected game: the previous selection's
    // requests are aborted, and a response that still slips through is dropped
    // by the id check on both the success and the error path.
    let detailsRequest = null;
    function beginDetailsRequest() {
      detailsRequest?.abort();
      const controller = new AbortController();
      detailsRequest = controller;
      return controller;
    }
    function isCurrentDetailsRequest(id, controller) {
      return controller === detailsRequest && !controller.signal.aborted && AppState.selectedId === id;
    }
    async function loadDoctor(game, controller) {
      const container = document.getElementById('doctorChecks');
      if (!container || !game?.game_id) { if (container) container.textContent = 'No game selected.'; return; }
      const id = game.id;
      try {
        const pre = await api('/api/v2/launch/preflight', {method:'POST', body: JSON.stringify({game_id: game.game_id}), signal: controller?.signal});
        if (controller && !isCurrentDetailsRequest(id, controller)) return;
        renderDoctorChecks(container, pre, game);
      } catch (error) {
        if (controller?.signal.aborted || (controller && !isCurrentDetailsRequest(id, controller))) return;
        container.innerHTML = `<span class="description">Doctor unavailable: ${escapeHtml(error.message)}</span>`;
      }
    }
    // The Remove access row for a folder grant made in this session.
    function grantRowHtml(game) {
      const granted = grantedAccess.get(String(game.game_id));
      if (!granted) return '';
      return `<div class="doctor-row" style="border-left:3px solid var(--focus);padding:var(--space-sm);margin:var(--space-sm) 0;background:var(--surface-card)"><div>${escapeHtml(t('library.grant.granted', {folder: granted.folder}))}</div><div style="margin-top:var(--space-xs)"><button type="button" class="icon-button" data-fix="revoke-access" data-app="${escapeHtml(granted.app_id)}" data-folder="${escapeHtml(granted.folder)}" style="border:1px solid var(--focus);color:var(--focus)">${escapeHtml(t('library.grant.revoke'))}</button></div></div>`;
    }
    // FE-70: the install route queues a facade job (`INSTALLS[app_id]`) and only
    // `/api/emulators` reports how it ended, which is exactly what the Emulators
    // panel polls. The Launch Doctor install button now reports that outcome in
    // place instead of leaving a permanent "Installing …" toast.
    async function watchDoctorEmulatorInstall(appId, button, { timeoutMs = 10 * 60 * 1000, intervalMs = 2000 } = {}) {
      if (button) setButtonBusy(button, true, t('notify.library.installing', {app: appId}));
      const deadline = Date.now() + timeoutMs;
      try {
        for (;;) {
          const emulator = await api('/api/emulators')
            .then(result => (result.emulators || []).find(item => item.app_id === appId) || null)
            .catch(() => null);
          const state = emulator?.job?.state || '';
          if (state === 'done') {
            notify(t('notify.library.emulator_installed', {app: appId}));
            await refresh();
            return;
          }
          if (state === 'error') {
            notify(emulator?.job?.error || t('notify.library.emulator_install_failed', {app: appId}));
            return;
          }
          if (Date.now() >= deadline) {
            notify(t('notify.library.emulator_install_timeout', {app: appId}));
            return;
          }
          await new Promise(resolve => setTimeout(resolve, intervalMs));
        }
      } finally {
        if (button) setButtonBusy(button, false);
      }
    }
    function renderDoctorChecks(container, preflight, game) {
      const checks = preflight.checks || [];
      const card = $('doctorCard');
      const chip = $('doctorStatusChip');
      if (!checks.length) {
        if (chip) { chip.textContent = 'Ready ✓'; chip.className = 'detail-summary-meta is-ok'; }
        if (card && !grantedAccess.has(String(game.game_id))) card.open = false;
        container.innerHTML = '<span class="description" style="color:var(--brand)">Ready to launch ✓</span>' + grantRowHtml(game);
        return;
      }
      const hasError = checks.some(c => c.severity === 'error');
      if (chip) {
        chip.textContent = `${checks.length} issue${checks.length === 1 ? '' : 's'}`;
        chip.className = `detail-summary-meta ${hasError ? 'is-error' : 'is-warn'}`;
      }
      if (card) card.open = true;
      container.innerHTML = checks.map(check => {
        const fix = check.fix_action || {};
        const kind = fix.kind || '';
        const payload = fix.payload || {};
        let fixBtn = '';
        if (kind === 'flatpak_install') {
          const app = payload.app_id || payload.flatpak_app_id || '';
          fixBtn = `<button type="button" class="primary" data-fix="flatpak" data-app="${escapeHtml(app)}" style="background:var(--brand);border:1px solid var(--focus);color:var(--on-active)">Install ${escapeHtml(app || 'emulator')}</button>`;
        } else if (kind === 'reveal_bios_path') {
          const p = payload.path || payload.name || '';
          fixBtn = `<button type="button" class="icon-button" data-fix="reveal" data-path="${escapeHtml(p)}" style="border:1px solid var(--focus);color:var(--focus)">Show BIOS folder</button>`;
        } else if (kind === 'pick_core') {
          const platforms = payload.platforms || payload.candidates || [];
          if (check.code === 'AMBIGUOUS_PLATFORM' && platforms.length) {
            const chips = platforms.map(pl => `<button type="button" class="platform" data-pick-platform="${escapeHtml(pl)}" data-game-id="${escapeHtml(game.game_id)}" style="border-color:var(--focus);color:var(--focus);background:var(--surface-card)">${escapeHtml(pl)}</button>`).join('');
            fixBtn = `<div class="extras" style="gap:var(--gap-tight);flex-wrap:wrap">${chips}</div>`;
          } else if (payload.core) {
            fixBtn = `<button type="button" class="icon-button" data-fix="pick-core" data-core="${escapeHtml(payload.core)}" style="border:1px solid var(--brand);color:var(--brand)">Choose core</button>`;
          } else {
            fixBtn = `<button type="button" class="icon-button" data-fix="pick" style="border:1px solid var(--brand);color:var(--brand)">Choose emulator</button>`;
          }
        } else if (kind === 'flatpak_grant') {
          // The emulator is installed but its sandbox cannot read this folder. The
          // exact command is shown; granting runs it only after the user confirms.
          fixBtn = `<code class="description" style="display:block;overflow-wrap:anywhere">${escapeHtml(payload.command || '')}</code>`
            + `<button type="button" class="primary" data-fix="grant-access" data-app="${escapeHtml(payload.app_id || '')}" data-folder="${escapeHtml(payload.path || '')}" data-command="${escapeHtml(payload.command || '')}">${escapeHtml(t('library.grant.button'))}</button>`
            + `<button type="button" class="icon-button" data-fix="copy-command" data-command="${escapeHtml(payload.command || '')}" style="border:1px solid var(--focus);color:var(--focus)">${escapeHtml(t('library.grant.copy'))}</button>`;
        } else if (kind === 'explain_token') {
          const inv = (payload.invalid_tokens || []).join(', ');
          fixBtn = `<button type="button" class="icon-button" data-fix="explain" data-tokens="${escapeHtml(inv)}" style="border:1px solid var(--focus);color:var(--focus)">Explain token</button>`;
        } else {
          fixBtn = `<span class="description">${escapeHtml(fix.label || '')}</span>`;
        }
        const severityColor = check.severity === 'error' ? 'var(--badge-danger-fg)' : 'var(--gold)';
        return `<div class="doctor-row" style="border-left:3px solid ${severityColor};padding:var(--space-sm);margin:var(--space-sm) 0;background:var(--surface-card)"><div><strong>${escapeHtml(check.code)}</strong>: ${escapeHtml(check.message)}</div><div style="margin-top:var(--space-xs)">${fixBtn}</div></div>`;
      }).join('') + grantRowHtml(game);
      // Bind fix actions
      container.querySelectorAll('[data-fix="flatpak"]').forEach(btn => btn.onclick = async () => {
        const app = btn.dataset.app;
        if (!app) return;
        try {
          await api('/api/emulators/install', {method:'POST', body: JSON.stringify({app_id: app})});
          notify(t('notify.library.installing', {app}));
        } catch (e) { notify(e.message); return; }
        // FE-70: `/api/emulators/install` only queues a facade job, so the button
        // stopped at "Installing …" whether the install worked or failed. Watch the
        // facade record the Emulators panel watches and report the real outcome.
        await watchDoctorEmulatorInstall(app, btn);
      });
      container.querySelectorAll('[data-fix="reveal"]').forEach(btn => btn.onclick = () => {
        const p = btn.dataset.path;
        if (p) { try { nativeReveal(p); } catch (e) { notify(t('notify.library.bios_path', {path: p})); } }
        else notify(t('notify.library.no_path_to_reveal'));
      });
      container.querySelectorAll('[data-pick-platform]').forEach(btn => btn.onclick = async () => {
        const platform = btn.dataset.pickPlatform;
        const gid = btn.dataset.gameId;
        try {
          const g = AppState.games.find(x => String(x.game_id) === String(gid));
          if (!g) return notify(t('notify.library.game_not_found'));
          // FE-67: `{...g, platform}` posted the whole record to /api/game, which
          // re-validates `path` and rewrites structured `notes`/`progress`. The bulk
          // patch sends only the field that changed.
          await api('/api/v2/games/bulk', {method:'POST', body: JSON.stringify({ids: [g.id], changes: {platform}})} );
          await refresh();
          notify(t('notify.library.platform_set', {platform}));
        } catch (e) { notify(e.message); }
      });
      container.querySelectorAll('[data-fix="pick"]').forEach(btn => btn.onclick = () => {
        // FE-70: a raw showModal() left the Profiles dialog empty (no profile list,
        // no emulator catalog) for anyone who had not opened it before.
        try { openProfiles(); } catch (e) { notify(t('notify.library.open_profiles')); }
      });
      container.querySelectorAll('[data-fix="pick-core"]').forEach(btn => btn.onclick = () => {
        openCorePicker(game, btn.dataset.core || '', fresh => loadDoctor(fresh, beginDetailsRequest()));
      });
      container.querySelectorAll('[data-fix="grant-access"]').forEach(btn => btn.onclick = async () => {
        const confirmed = await confirmAction({
          title: t('library.grant.title'),
          message: btn.dataset.command,
          consequence: t('library.grant.consequence'),
          confirmLabel: t('library.grant.confirm'),
        });
        if (!confirmed) return;
        try {
          await api('/api/v2/launch/grant', {method: 'POST', body: JSON.stringify({app_id: btn.dataset.app, folder: btn.dataset.folder})});
          grantedAccess.set(String(game.game_id), {app_id: btn.dataset.app, folder: btn.dataset.folder});
          notify(t('notify.library.access_granted'));
          loadDoctor(game, beginDetailsRequest());
        } catch (error) {
          notify(error.message);
        }
      });
      container.querySelectorAll('[data-fix="revoke-access"]').forEach(btn => btn.onclick = async () => {
        const confirmed = await confirmAction({
          title: t('library.grant.revoke_title'),
          message: btn.dataset.folder,
          consequence: t('library.grant.revoke_consequence'),
        });
        if (!confirmed) return;
        try {
          await api('/api/v2/launch/grant/undo', {method: 'POST', body: JSON.stringify({app_id: btn.dataset.app, folder: btn.dataset.folder})});
          grantedAccess.delete(String(game.game_id));
          notify(t('notify.library.access_removed'));
          loadDoctor(game, beginDetailsRequest());
        } catch (error) {
          notify(error.message);
        }
      });
      container.querySelectorAll('[data-fix="copy-command"]').forEach(btn => btn.onclick = async () => {
        const command = btn.dataset.command || '';
        try {
          await navigator.clipboard.writeText(command);
          notify(t('notify.library.command_copied'));
        } catch {
          notify(command);
        }
      });
      container.querySelectorAll('[data-fix="explain"]').forEach(btn => btn.onclick = () => {
        const toks = btn.dataset.tokens || '';
        notify(t('notify.library.unknown_tokens', {tokens: toks, path: '{path}', name: '{name}', platform: '{platform}'}));
      });
    }
    async function loadRelated(id, controller) {
      try {
        const result = await api(`/api/related/rich?id=${id}`, {signal: controller?.signal});
        if (!$('relatedGames')) return;
        if (controller && !isCurrentDetailsRequest(id, controller)) return;
        if (AppState.selectedId !== id) return;
        const related = (result.items || []).map(item => ({...item, game:AppState.games.find(game => game.id === item.id)})).filter(item => item.game);
        $('relatedGames').innerHTML = related.length ? related.map(item => `<button class="related-game" data-related="${item.game.id}" title="${escapeHtml(item.reasons.join(', '))}">${escapeHtml(item.game.name)}<small>${escapeHtml(item.reasons.join(' · '))}</small></button>`).join('') : '<span class="description">No related games are in this library yet.</span>';
        document.querySelectorAll('[data-related]').forEach(button => button.onclick = () => selectGame(Number(button.dataset.related)));
      } catch(error) {
        // F5: the catch painted into whatever container existed when it resolved,
        // so a slow failure on a game the user has already left overwrote the
        // current pane. Aborted and superseded requests write nothing.
        if (controller?.signal.aborted) return;
        if (controller && !isCurrentDetailsRequest(id, controller)) return;
        if ($('relatedGames')) $('relatedGames').textContent = error.message;
      }
    }
    function renderSmartCollections() {
      const container = $('smartCollections');
      if (!container) return;
      const items = AppState.smartCollections || [];
      const isEmpty = !items.length;
      container.classList.toggle('sidebar-section-empty', isEmpty);
      if (container.previousElementSibling?.classList.contains('section-title')) {
        container.previousElementSibling.classList.toggle('sidebar-section-empty', isEmpty);
      }
      const activeQuery = ($('sidebarSearch')?.value || '').trim();
      container.innerHTML = items.length ? items.map(item => `<div class="playlist-row"><button class="platform ${activeQuery && item.query === activeQuery ? 'active' : ''}" data-smart-collection="${escapeHtml(item.name)}" title="${escapeHtml(item.query)}">${escapeHtml(item.name)}</button><button class="playlist-delete" data-delete-collection="${escapeHtml(item.name)}" aria-label="Delete ${escapeHtml(item.name)}">×</button></div>`).join('') : '';
      document.querySelectorAll('[data-smart-collection]').forEach(button => button.onclick = () => {
        const item = items.find(entry => entry.name === button.dataset.smartCollection);
        if (!item) return;
        leaveActivePreset();
        AppState.activePlaylist = '';
        $('sidebarSearch').value = item.query;
        refreshSmartQuery(item.query);
        render();
      });
      document.querySelectorAll('[data-delete-collection]').forEach(button => button.onclick = async () => {
        const ok = await confirmAction({
          title: 'Delete collection',
          target: button.dataset.deleteCollection,
          consequence: 'This saved query will be removed.',
          retained: 'Games and other collections remain.',
          recovery: 'Re-run the search and save it again.',
          destructive: true,
          confirmLabel: 'Delete',
        });
        if (!ok) return;
        try {
          await api('/api/v2/collections/delete', {method: 'POST', body: JSON.stringify({name: button.dataset.deleteCollection})});
          await refresh();
          notify(t('notify.library.collection_deleted'));
        } catch (error) { notify(error.message); }
      });
    }
    function render() { applyDetailsLayout(); renderQueryChips(); renderPlatformCategories(); renderPlatforms(); renderSourceFilter(); bindSourceFilter(); renderPlaylists(); renderFilterPresets(); renderSmartCollections(); renderGrid(); renderDetails(); markFilterAria(); renderFilterButtonTooltip(); applySidebarVisibility(); syncHash(); $('status').textContent = `${t('library.games_count', { count: AppState.games.length })} · ${t('library.local_library_meta')}`; }
    function collectionStats(items) {
      const completed = items.filter(game => ['Beaten','Completed','Mastered'].includes(game.progress)).length;
      const playtime = items.reduce((total, game) => total + Number(game.total_playtime_seconds || game.playtime_seconds || 0), 0);
      const plays = items.reduce((total, game) => total + Number(game.play_count || 0), 0);
      return `<div class="collection-summary"><div class="collection-stat"><small>Games</small><strong>${items.length}</strong></div><div class="collection-stat"><small>Completed</small><strong>${completed}</strong></div><div class="collection-stat"><small>Play time</small><strong>${duration(playtime)}</strong></div><div class="collection-stat"><small>Launches</small><strong>${plays}</strong></div><div class="collection-stat"><small>Favorites</small><strong>${items.filter(game => game.favorite).length}</strong></div><div class="collection-stat"><small>Missing files</small><strong>${items.filter(game => !game.path_exists).length}</strong></div></div>`;
    }
    // ── Backlog management (F4) ──────────────────────────────────────────
    // Re-fetch library state and re-render after a backlog mutation.
    async function backlogRefresh() {
      await refresh();
    }
    function wireBacklogControls(game) {
      const progressSelect = $('backlogProgress');
      if (progressSelect) progressSelect.onchange = async () => {
        try {
          await api('/api/v2/library/progress/set', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, progress: progressSelect.value || 'Unplayed' }) });
          game.progress = progressSelect.value;
          // F1: `filteredGames()` is memoized against AppState._refreshCounter,
          // and `progress` is a filter field -- View = "Playing" kept reading the
          // list computed while the game was Unplayed, so the game you just
          // marked "Playing" never appeared. favorite() already bumps this for
          // the same kind of in-place mutation.
          AppState._refreshCounter = (AppState._refreshCounter || 0) + 1;
          renderGrid();
          renderDetails();
          notify(t('backlog.status_saved'));
        } catch(error) { notify(error.message); }
      };
      document.querySelectorAll('[data-star-detail]').forEach(wrap => {
        wrap.querySelectorAll('.star').forEach(button => button.onclick = async () => {
          try {
            await api('/api/v2/library/rating/set', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, user_rating: Number(button.dataset.star) }) });
            game.user_rating = Number(button.dataset.star);
            renderGrid();
            renderDetails();
            notify(t('backlog.rating_saved'));
          } catch(error) { notify(error.message); }
        });
      });
      if ($('logPlaytimeButton')) $('logPlaytimeButton').onclick = () => openPlaytimeDialog(game);
      document.querySelectorAll('[data-session-edit]').forEach(button => button.onclick = () => openPlaytimeDialog(game, Number(button.dataset.sessionEdit)));
      document.querySelectorAll('[data-session-delete]').forEach(button => button.onclick = async () => {
        try {
          await api('/api/v2/library/playtime/delete', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, index: Number(button.dataset.sessionDelete) }) });
          await backlogRefresh();
          notify(t('backlog.playtime_deleted'));
        } catch(error) { notify(error.message); }
      });
      if ($('addNoteButton')) $('addNoteButton').onclick = () => openNoteDialog(game);
      document.querySelectorAll('[data-note-edit]').forEach(button => button.onclick = () => openNoteDialog(game, Number(button.dataset.noteEdit)));
      document.querySelectorAll('[data-note-delete]').forEach(button => button.onclick = async () => {
        try {
          await api('/api/v2/library/notes/delete', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, index: Number(button.dataset.noteDelete) }) });
          await backlogRefresh();
          notify(t('backlog.note_deleted'));
        } catch(error) { notify(error.message); }
      });
    }
    // FE-60: both backlog dialogs are built once and reused per game, so every
    // translated label is refilled from `t()` -- when a dialog is built and again
    // whenever the language changes -- instead of freezing the first open's copy.
    function playtimeDialogMarkup() {
      return `<form method="dialog"><div class="dialog-head"><h2 id="playtimeTitle">${escapeHtml(t('backlog.log_playtime'))}</h2><button type="button" id="closePlaytime" aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="form-grid">
          <label class="field"><span id="playtimeHoursLabel">${escapeHtml(t('backlog.hours'))}</span><input id="playtimeHours" type="number" min="0" max="24"></label>
          <label class="field"><span id="playtimeMinutesLabel">${escapeHtml(t('backlog.minutes'))}</span><input id="playtimeMinutes" type="number" min="0" max="59"></label>
          <label class="field"><span id="playtimeDateLabel">${escapeHtml(t('backlog.date'))}</span><input id="playtimeDate" type="date"></label>
          <label class="field wide"><span id="playtimeNoteLabel">${escapeHtml(t('backlog.note'))}</span><input id="playtimeNote" maxlength="200"></label>
        </div><div class="dialog-actions"><button type="button" class="icon-button" id="cancelPlaytime">${escapeHtml(t('backlog.cancel'))}</button><button class="primary" id="savePlaytime">${escapeHtml(t('backlog.save'))}</button></div></form>`;
    }

    function noteDialogMarkup() {
      return `<form method="dialog"><div class="dialog-head"><h2 id="noteTitle">${escapeHtml(t('backlog.add_note'))}</h2><button type="button" id="closeNote" aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="form-grid">
          <label class="field wide"><span id="noteTextLabel">${escapeHtml(t('backlog.note'))}</span><textarea id="noteText" maxlength="2000" rows="4"></textarea></label>
        </div><div class="dialog-actions"><button type="button" class="icon-button" id="cancelNote">${escapeHtml(t('backlog.cancel'))}</button><button class="primary" id="saveNote">${escapeHtml(t('backlog.save'))}</button></div></form>`;
    }

    function retitleBacklogDialogs() {
      const playtime = $('playtimeDialog');
      if (playtime) {
        const labels = {
          playtimeTitle: 'backlog.log_playtime',
          playtimeHoursLabel: 'backlog.hours',
          playtimeMinutesLabel: 'backlog.minutes',
          playtimeDateLabel: 'backlog.date',
          playtimeNoteLabel: 'backlog.note',
          cancelPlaytime: 'backlog.cancel',
          savePlaytime: 'backlog.save',
          closePlaytime: 'common.close',
        };
        Object.entries(labels).forEach(([id, key]) => {
          const element = playtime.querySelector(`#${id}`);
          if (!element) return;
          if (id === 'closePlaytime') element.setAttribute('aria-label', t(key));
          else element.textContent = t(key);
        });
      }
      const note = $('noteDialog');
      if (note) {
        const labels = {
          noteTitle: 'backlog.add_note',
          noteTextLabel: 'backlog.note',
          cancelNote: 'backlog.cancel',
          saveNote: 'backlog.save',
          closeNote: 'common.close',
        };
        Object.entries(labels).forEach(([id, key]) => {
          const element = note.querySelector(`#${id}`);
          if (!element) return;
          if (id === 'closeNote') element.setAttribute('aria-label', t(key));
          else element.textContent = t(key);
        });
      }
    }

    // Manual playtime log/edit dialog. One shared <dialog> reused per game.
    function openPlaytimeDialog(game, editIndex = null) {
      const sessions = game.manual_sessions || [];
      const existing = editIndex === null ? {} : (sessions[editIndex] || {});
      let dialog = $('playtimeDialog');
      if (!dialog) {
        dialog = document.createElement('dialog');
        dialog.id = 'playtimeDialog';
        dialog.innerHTML = playtimeDialogMarkup();
        document.body.append(dialog);
      }
      retitleBacklogDialogs();
      const seconds = Number(existing.seconds || 0);
      $('playtimeHours').value = Math.floor(seconds / 3600);
      $('playtimeMinutes').value = Math.floor((seconds % 3600) / 60);
      $('playtimeDate').value = existing.date || new Date().toISOString().slice(0, 10);
      $('playtimeNote').value = existing.note || '';
      $('closePlaytime').onclick = () => closeDialog(dialog);
      $('cancelPlaytime').onclick = () => closeDialog(dialog);
      $('savePlaytime').onclick = async event => {
        event.preventDefault();
        const total = Number($('playtimeHours').value || 0) * 3600 + Number($('playtimeMinutes').value || 0) * 60;
        if (!(total >= 1 && total <= 86400)) return notify(t('backlog.playtime_range'));
        // FE-60: `id` is only an array index, so a row shift between render and
        // save could write the session into a different game. The stable id wins.
        const body = { id: game.id, game_id: game.game_id, date: $('playtimeDate').value, seconds: total, note: $('playtimeNote').value };
        if (editIndex !== null) body.index = editIndex;
        try {
          await api(editIndex === null ? '/api/v2/library/playtime/log' : '/api/v2/library/playtime/update', { method: 'POST', body: JSON.stringify(body) });
          closeDialog(dialog);
          await backlogRefresh();
          notify(t('backlog.playtime_saved'));
        } catch(error) { notify(error.message); }
      };
      openDialog(dialog);
    }
    // Dated note add/edit dialog.
    function openNoteDialog(game, editIndex = null) {
      const existing = editIndex === null ? '' : ((game.notes || [])[editIndex] || {}).text || '';
      let dialog = $('noteDialog');
      if (!dialog) {
        dialog = document.createElement('dialog');
        dialog.id = 'noteDialog';
        dialog.innerHTML = noteDialogMarkup();
        document.body.append(dialog);
      }
      retitleBacklogDialogs();
      $('noteText').value = existing;
      $('closeNote').onclick = () => closeDialog(dialog);
      $('cancelNote').onclick = () => closeDialog(dialog);
      $('saveNote').onclick = async event => {
        event.preventDefault();
        try {
          // FE-60: same stable-id rule as the playtime dialog.
          const body = { id: game.id, game_id: game.game_id, text: $('noteText').value };
          if (editIndex !== null) body.index = editIndex;
          await api(editIndex === null ? '/api/v2/library/notes/add' : '/api/v2/library/notes/update', { method: 'POST', body: JSON.stringify(body) });
          closeDialog(dialog);
          await backlogRefresh();
          notify(t('backlog.note_saved'));
        } catch(error) { notify(error.message); }
      };
      openDialog(dialog);
    }

    // ── End backlog management ─────────────────────────────────────────
    const BIGBOX_HIDDEN_KEYS = { Platform: 'platforms', Category: 'categories', Playlist: 'playlists' };
    function bigBoxHiddenControl(kind, name) {
      const key = BIGBOX_HIDDEN_KEYS[kind] || 'platforms';
      const hidden = (AppState.appSettings[`bigbox_hidden_${key}`] || []).includes(name);
      return `<div class="detail-card"><h3>Big Box</h3><label class="check"><input type="checkbox" data-bigbox-hidden="${key}" data-bigbox-hidden-name="${escapeHtml(name)}" ${hidden ? 'checked' : ''}> Hide this ${kind.toLowerCase()} from Big Box</label></div>`;
    }
    function bindBigBoxHiddenControls() {
      document.querySelectorAll('[data-bigbox-hidden]').forEach(input => {
        input.onchange = async () => {
          const key = `bigbox_hidden_${input.dataset.bigboxHidden}`;
          const list = new Set(AppState.appSettings[key] || []);
          if (input.checked) list.add(input.dataset.bigboxHiddenName);
          else list.delete(input.dataset.bigboxHiddenName);
          try {
            AppState.appSettings = await api('/api/settings', { method: 'POST', body: JSON.stringify({ [key]: [...list] }) });
            notify(t('notify.settings.saved'));
          } catch (error) {
            input.checked = !input.checked;
            notify(error.message);
          }
        };
      });
    }
    function renderCollectionDetails(title, items, kind) {
      const lastPlayed = [...items].filter(game => game.last_played).sort((a,b) => String(b.last_played).localeCompare(String(a.last_played)))[0];
      const mostPlayed = [...items].sort((a,b) => Number(b.play_count || 0) - Number(a.play_count || 0))[0];
      const random = items[Math.floor(Math.random() * items.length)];
      $('details').innerHTML = `${detailsResizeHandleMarkup()}<div class="platform-panel"><button type="button" class="detail-close-btn detail-close-panel" id="closeDetailsButton" aria-label="${escapeHtml(t('library.close_details'))}" title="${escapeHtml(t('library.close_details'))}">×</button><div class="hero-kicker">${escapeHtml(kind)}</div><h2>${escapeHtml(title)}</h2><p class="description">${escapeHtml(t('library.games_in_view', { count: items.length }))}</p>${collectionStats(items)}${bigBoxHiddenControl(kind, title)}<div class="detail-card"><h3>Quick actions</h3><div class="extras">${random ? `<button class="primary" id="playRandomCollection">Play random</button>` : ''}${lastPlayed ? `<button class="icon-button" data-collection-game="${lastPlayed.id}">Last played · ${escapeHtml(lastPlayed.name)}</button>` : ''}${mostPlayed ? `<button class="icon-button" data-collection-game="${mostPlayed.id}">Most played · ${escapeHtml(mostPlayed.name)}</button>` : ''}</div></div><div class="detail-card"><h3>Featured games</h3><div class="related-grid">${items.slice(0,8).map(game => `<button class="related-game" data-collection-game="${game.id}" title="${escapeHtml(game.name)}">${escapeHtml(game.name)}</button>`).join('') || '<span class="description">No games found.</span>'}</div></div></div>`;
      bindDetailsResize();
      if ($('closeDetailsButton')) $('closeDetailsButton').onclick = () => {
        if (kind === 'Playlist') AppState.activePlaylist = '';
        else if (kind === 'Category') AppState.platformCategory = 'all';
        render();
      };
      if (random) $('playRandomCollection').onclick = () => launch(random.id);
      document.querySelectorAll('[data-collection-game]').forEach(button => button.onclick = () => selectGame(Number(button.dataset.collectionGame)));
      bindBigBoxHiddenControls();
    }
    async function renderPlatformDetails(platformName) {
      // FE-63: the documents fetch is `await`ed, so quickly switching platforms let
      // a slow response paint the previous platform's pane over the newly selected
      // one. Each call takes a ticket; a stale one drops its result.
      const gen = ++platformDetailsGen;
      const count = AppState.games.filter(game => (game.platform || 'Unspecified') === platformName).length;
      const items = AppState.games.filter(game => (game.platform || 'Unspecified') === platformName);
      let documents = [];
      try {
        const result = await api(`/api/platform/documents?platform=${encodeURIComponent(platformName)}`);
        if (gen !== platformDetailsGen || AppState.selectedId !== null || AppState.platform !== platformName) return;
        documents = result.documents || [];
      } catch(error) {
        if (gen !== platformDetailsGen || AppState.selectedId !== null || AppState.platform !== platformName) return;
        documents = AppState.appSettings.platform_documents?.[platformName] || [];
      }
      // FE-69: a freshly picked video needs a URL the browser has not cached yet,
      // otherwise the new <video> replays the previous file (or a stale 404).
      const platformVideoUrl = apiPath(`/api/platform/video?platform=${encodeURIComponent(platformName)}&v=${encodeURIComponent(String(platformVideoEpoch))}&token=${encodeURIComponent(token)}`);
      const platformVideo = AppState.appSettings.platform_videos?.[platformName]
        ? `<div class="detail-card"><h3>Platform video</h3><video class="platform-video" controls preload="metadata" src="${platformVideoUrl}"></video></div>`
        : '';
      $('details').innerHTML = `${detailsResizeHandleMarkup()}<div class="platform-panel"><button type="button" class="detail-close-btn detail-close-panel" id="closeDetailsButton" aria-label="${escapeHtml(t('library.close_details'))}" title="${escapeHtml(t('library.close_details'))}">×</button><div class="hero-kicker">Platform</div><h2>${escapeHtml(platformName)}</h2><p class="description">${escapeHtml(t('library.games_in_platform_view', { count }))}</p>${collectionStats(items)}${bigBoxHiddenControl('Platform', platformName)}<div class="detail-card"><h3>Platform</h3><div class="extras"><button type="button" class="icon-button" id="platformRename">Rename platform</button><button type="button" class="icon-button" id="platformDelete">Delete platform</button></div></div><div class="detail-card"><h3>Emulator settings for this platform</h3><label class="field"><span>Adapter id, blank uses detection</span><input id="platformEmulatorAdapter" value="${escapeHtml(AppState.appSettings.emulator_platform_settings?.[platformName]?.adapter_id || '')}"></label><label class="field"><span>RetroArch core</span><input id="platformEmulatorCore" placeholder="snes9x_libretro.so" value="${escapeHtml(AppState.appSettings.emulator_platform_settings?.[platformName]?.retroarch_core || '')}"></label><label class="field"><span>Extra arguments</span><input id="platformEmulatorArgs" value="${escapeHtml(AppState.appSettings.emulator_platform_settings?.[platformName]?.extra_args || '')}"></label><div class="extras"><button type="button" class="icon-button" id="platformEmulatorSave">Save emulator settings</button></div></div><div class="detail-card"><h3>Presentation</h3><label class="field"><span>Cover model</span><select id="platformCoverModel"><option value="">Use global setting</option><option value="box">Box</option><option value="jewel">Jewel case</option><option value="long_jewel">Long jewel case</option><option value="double_jewel">Double jewel case</option><option value="cassette">Cassette</option><option value="none">Flat cover</option></select></label><label class="field"><span>Cassette back</span><select id="platformModelBack"><option value="">Use global setting</option><option value="straight">Straight</option><option value="angled">Angled</option></select></label><label class="field"><span>Cassette case</span><select id="platformModelCase"><option value="">Use global setting</option><option value="clear">Clear</option><option value="solid">Solid</option></select></label><label class="field"><span>3D rotation lock</span><select id="platformModelRotation"><option value="">Use global setting</option><option value="free">Free rotation</option><option value="horizontal">Lock horizontal</option><option value="vertical">Lock vertical</option></select></label><div class="platform-model-preview" id="platformModelPreview"></div><div class="extras"><button type="button" class="icon-button" id="platformVideoPick">Choose platform video</button><button type="button" class="icon-button" id="platformVideoClear">Clear platform video</button></div><p class="description" id="platformVideoStatus">${AppState.appSettings.platform_videos?.[platformName] ? 'A platform video is configured.' : 'No platform video configured.'}</p></div>${platformVideo}<div class="detail-card"><h3>Platform documents</h3>${documents.length ? `<div class="extras">${documents.map((item,index) => `<span class="extras"><button class="icon-button" data-platform-doc="${index}">${escapeHtml(item.name)}</button><button class="icon-button" data-platform-doc-up="${index}" aria-label="Move ${escapeHtml(item.name)} up">↑</button><button class="icon-button" data-platform-doc-down="${index}" aria-label="Move ${escapeHtml(item.name)} down">↓</button></span>`).join('')}</div>` : '<p class="description">No platform documents configured yet.</p>'}<div class="extras"><button class="icon-button" id="editPlatformDocuments">Edit platform documents</button></div></div><div class="detail-card"><h3>Platform shortcuts</h3><div class="extras"><button class="primary" id="platformRandom">Play random</button>${items.filter(game => game.last_played).sort((a,b) => String(b.last_played).localeCompare(String(a.last_played)))[0] ? `<button class="icon-button" id="platformLast">Last played</button>` : ''}${items.sort((a,b) => Number(b.play_count || 0) - Number(a.play_count || 0))[0] ? `<button class="icon-button" id="platformMost">Most played</button>` : ''}</div></div></div>`;
      bindDetailsResize();
      if ($('closeDetailsButton')) $('closeDetailsButton').onclick = () => {
        AppState.platform = 'all';
        render();
      };
      if ($('platformRename')) $('platformRename').onclick = async () => {
        const newName = await promptInput({ title: `Rename ${platformName}`, message: 'Games, profiles, playlists, and platform settings move to the new name.', label: 'New platform name', defaultValue: platformName });
        if (!newName || newName === platformName) return;
        const migrate = await confirmAction({ title: 'Move media files', target: newName, consequence: 'Media files under this platform folder move with the platform.', retained: 'Files outside the platform media folder are not touched.', recovery: 'Rename back to restore the folder path.', confirmLabel: 'Move media' });
        try {
          const result = await api('/api/v2/platform/rename', { method: 'POST', body: JSON.stringify({ old: platformName, new: newName, migrate_media: migrate }) });
          AppState.platform = newName;
          await refresh();
          notify(t('notify.app.platform_renamed', {old: platformName, new: newName, games: result.games, media: result.media_moved}));
        } catch (error) { notify(error.message); }
      };
      if ($('platformDelete')) $('platformDelete').onclick = async () => {
        const typed = await promptInput({ title: `Delete ${platformName}`, message: t('library.platform_delete_message', { count }), label: 'Platform name', defaultValue: '' });
        if (typed !== platformName) { if (typed !== null) notify(t('notify.app.platform_name_mismatch')); return; }
        const removeMedia = await confirmAction({ title: 'Delete associated media', target: platformName, consequence: 'Files under the platform media folder will be deleted.', retained: 'ROMs, saves, and media outside that folder remain.', recovery: 'Media must be re-downloaded.', destructive: true, confirmLabel: 'Delete media', focusTarget: 'cancel' });
        try {
          const result = await api('/api/v2/platform/delete', { method: 'POST', body: JSON.stringify({ name: platformName, delete_media: removeMedia, confirm: platformName }) });
          AppState.platform = 'all';
          await refresh();
          notify(t('notify.app.platform_deleted', {platform: platformName, games: result.games}));
        } catch (error) { notify(error.message); }
      };
      if ($('platformEmulatorSave')) $('platformEmulatorSave').onclick = async () => {
        const settings = { ...(AppState.appSettings.emulator_platform_settings || {}) };
        settings[platformName] = {
          adapter_id: $('platformEmulatorAdapter').value.trim(),
          retroarch_core: $('platformEmulatorCore').value.trim(),
          extra_args: $('platformEmulatorArgs').value.trim(),
        };
        try {
          AppState.appSettings = await api('/api/settings', { method: 'POST', body: JSON.stringify({ emulator_platform_settings: settings }) });
          notify(t('notify.app.platform_emulator_saved', {platform: platformName}));
        } catch (error) { notify(error.message); }
      };
      const modelControls = [
        ['platformCoverModel', 'cover_model_by_platform'],
        ['platformModelBack', 'model_back_by_platform'],
        ['platformModelCase', 'model_case_by_platform'],
        ['platformModelRotation', 'model_rotation_lock_by_platform'],
      ];
      const previewBase = items.find(item => item.has_cover) || items[0] || { name: platformName, platform: platformName, has_cover: false };
      const renderPlatformPreview = () => {
        const host = $('platformModelPreview');
        if (!host) return;
        host.innerHTML = renderCoverModel({ ...previewBase, cover_model: $('platformCoverModel')?.value || '' }, {
          back: $('platformModelBack')?.value || undefined,
          caseStyle: $('platformModelCase')?.value || undefined,
          rotationLock: $('platformModelRotation')?.value || undefined,
          tools: false,
        });
        bindCoverModel(host);
      };
      modelControls.forEach(([id, key]) => {
        const select = $(id);
        if (!select) return;
        select.value = AppState.appSettings[key]?.[platformName] || '';
        select.onchange = async event => {
          try {
            const map = { ...(AppState.appSettings[key] || {}) };
            if (event.target.value) map[platformName] = event.target.value;
            else delete map[platformName];
            AppState.appSettings = await api('/api/settings', { method: 'POST', body: JSON.stringify({ [key]: map }) });
            renderPlatformPreview();
            notify(t('notify.app.cover_model_saved'));
          } catch (error) { notify(error.message); }
        };
      });
      renderPlatformPreview();
      if ($('platformVideoPick')) $('platformVideoPick').onclick = async () => {
        const path = await nativePickFile(`Choose a video for ${platformName}`);
        if (!path) return;
        try {
          const result = await api('/api/platform/videos', { method: 'POST', body: JSON.stringify({ platform: platformName, path }) });
          AppState.appSettings.platform_videos = { ...(AppState.appSettings.platform_videos || {}), [platformName]: result.path };
          platformVideoEpoch += 1;
          // FE-69: the pick only updated the status line, so the new video got no
          // <video> card until the user left the platform and came back.
          await renderPlatformDetails(platformName);
          notify(t('notify.app.platform_video_saved'));
        } catch (error) { notify(error.message); }
      };
      if ($('platformVideoClear')) $('platformVideoClear').onclick = async () => {
        try {
          await api('/api/platform/videos', { method: 'POST', body: JSON.stringify({ platform: platformName, clear: true }) });
          const map = { ...(AppState.appSettings.platform_videos || {}) };
          delete map[platformName];
          AppState.appSettings.platform_videos = map;
          platformVideoEpoch += 1;
          // FE-69: the card kept the cleared file playing until the pane was rebuilt.
          await renderPlatformDetails(platformName);
        } catch (error) { notify(error.message); }
      };
      if (items.length) $('platformRandom').onclick = () => launch(items[Math.floor(Math.random() * items.length)].id);
      const last = items.filter(game => game.last_played).sort((a,b) => String(b.last_played).localeCompare(String(a.last_played)))[0];
      const most = [...items].sort((a,b) => Number(b.play_count || 0) - Number(a.play_count || 0))[0];
      if (last && $('platformLast')) $('platformLast').onclick = () => selectGame(last.id);
      if (most && $('platformMost')) $('platformMost').onclick = () => selectGame(most.id);
      $('editPlatformDocuments').onclick = async () => {
        const current = (AppState.appSettings.platform_documents?.[platformName] || documents).map(item => `${item.name} | ${item.path}`).join('\n');
        const value = await promptInput({
          title: `Platform documents for ${platformName}`,
          message: 'One per line: Name | Path',
          label: 'Documents',
          defaultValue: current,
        });
        if (value === null) return;
        const rows = value.split('\n').map(line => line.trim()).filter(Boolean).map(line => { const [name,...rest] = line.split('|'); return {name:(name || '').trim(), path:rest.join('|').trim()}; }).filter(item => item.name && item.path);
        try {
          await api('/api/platform/documents',{method:'POST',body:JSON.stringify({platform:platformName,documents:rows})});
          AppState.appSettings.platform_documents = {...(AppState.appSettings.platform_documents || {}), [platformName]: rows};
          renderPlatformDetails(platformName);
          notify(t('notify.library.platform_docs_saved'));
        } catch(error) { notify(error.message); }
      };
      const movePlatformDocument = async (index, delta) => {
        const target = index + delta;
        if (target < 0 || target >= documents.length) return;
        const rows = [...documents];
        const [item] = rows.splice(index, 1);
        rows.splice(target, 0, item);
        try {
          await api('/api/platform/documents',{method:'POST',body:JSON.stringify({platform:platformName,documents:rows,reorder:true})});
          AppState.appSettings.platform_documents = {...(AppState.appSettings.platform_documents || {}), [platformName]: rows};
          await renderPlatformDetails(platformName);
        } catch(error) { notify(error.message); }
      };
      document.querySelectorAll('[data-platform-doc]').forEach(button => button.onclick = () => {
        const doc = documents[Number(button.dataset.platformDoc)];
        if (!doc) return;
        openReader({id:'platform', documents:[doc], name:platformName}, 0, apiPath(`/api/platform/document?platform=${encodeURIComponent(platformName)}&index=${button.dataset.platformDoc}&token=${encodeURIComponent(token)}`));
      });
      document.querySelectorAll('[data-platform-doc-up]').forEach(button => button.onclick = () => movePlatformDocument(Number(button.dataset.platformDocUp), -1));
      document.querySelectorAll('[data-platform-doc-down]').forEach(button => button.onclick = () => movePlatformDocument(Number(button.dataset.platformDocDown), 1));
      bindBigBoxHiddenControls();
    }
    async function favorite(id) { try { const result = await api('/api/favorite',{method:'POST',body:JSON.stringify({id,game_id:gameIdOf(id)})}); const game = AppState.games.find(item => item.id === id); if (game) { game.favorite = result.favorite; AppState._refreshCounter = (AppState._refreshCounter || 0) + 1; } renderGrid(); renderDetails(); } catch(error) { notify(error.message); } }
    async function updateGameStatus(id, progress) {
      const game = AppState.games.find(item => item.id === id);
      if (!game) return;
      try { await api('/api/game',{method:'POST',body:JSON.stringify({id,game_id:game.game_id,game:{...game,progress}})}); await refresh(); notify(t('notify.library.progress_set', {progress: progress || t('notify.library.not_set')})); } catch(error) { notify(error.message); }
    }
    async function removeGame(id,name) {
      const ok = await confirmAction({
        title: 'Remove game',
        target: name,
        consequence: 'This game will be removed from OpenBox.',
        retained: 'Game files on disk are not deleted.',
        recovery: 'Re-import the folder or add the game again.',
        destructive: true,
        confirmLabel: 'Remove',
      });
      if (!ok) return;
      const alsoDeleteMedia = await confirmAction({
        title: 'Delete media files',
        target: name,
        consequence: 'Associated media files listed in this game entry will be deleted.',
        retained: 'ROM and save files outside the media list remain.',
        recovery: 'Re-download metadata media later.',
        destructive: true,
        confirmLabel: 'Delete media',
      });
      try {
        // v2 delete is a soft delete into the trash bin; the toast offers Undo.
        const result = await api('/api/v2/library/trash',{method:'POST',body:JSON.stringify({id,game_id:gameIdOf(id),delete_media:alsoDeleteMedia})});
        AppState.selectedId = null;
        await refresh();
        showTrashUndoToast(result.name || name, result.trash_id);
      } catch(error) { notify(error.message); }
    }
    async function launchExtra(id,kind,index) { try { await api('/api/extra/launch',{method:'POST',body:JSON.stringify({id,game_id:gameIdOf(id),kind,index})}); notify(t('notify.library.opened')); } catch(error) { notify(error.message); } }
    // ── Trash bin (S3): toast undo + trash view ──────────────────────────────
    // The View select gains a Trash option at runtime (index.html is owned by
    // other lanes); selecting it renders the bounded bin served by
    // GET /api/v2/library/trash. v2 delete soft-deletes; Undo restores.
    const TRASH_VIEW = 'trash';
    const TRASH_TOAST_MS = 8000;
    let _trashItems = null;
    function isTrashView() { return $('view')?.value === TRASH_VIEW; }
    function ensureTrashViewOption() {
      const select = $('view');
      if (!select) return;
      let option = [...select.options].find(item => item.value === TRASH_VIEW);
      if (!option) {
        option = document.createElement('option');
        option.value = TRASH_VIEW;
        select.appendChild(option);
      }
      option.textContent = t('trash.view');
    }
    function showTrashUndoToast(name, trashId) {
      if (!trashId) { notify(t('trash.moved', {name})); return; }
      // The toast manager owns the surface. Writing #toast.innerHTML here is
      // what destroyed a live Undo button whenever a trophy unlocked.
      showToast({
        level: 'info',
        text: t('trash.moved', {name}),
        action: t('trash.undo'),
        ms: TRASH_TOAST_MS,
        onAction: () => restoreTrashEntry(trashId),
      });
    }
    async function loadTrashItems() {
      try {
        const result = await api('/api/v2/library/trash');
        _trashItems = Array.isArray(result.items) ? result.items : [];
      } catch (error) {
        _trashItems = [];
        notify(error.message);
      }
      return _trashItems;
    }
    async function restoreTrashEntry(trashId) {
      try {
        const result = await api('/api/v2/library/trash/restore',{method:'POST',body:JSON.stringify({trash_id:trashId})});
        _trashItems = null;
        await refresh();
        notify(t('trash.restored', {name: result.name || ''}));
      } catch(error) { notify(error.message); }
    }
    async function purgeTrashEntry(trashId, name) {
      const ok = await confirmAction({
        title: t('trash.delete_forever'),
        target: name,
        consequence: t('trash.purge_consequence'),
        retained: t('trash.purge_retained'),
        recovery: t('trash.purge_recovery'),
        destructive: true,
        confirmLabel: t('trash.delete_forever'),
      });
      if (!ok) return;
      try {
        await api('/api/v2/library/trash/purge',{method:'POST',body:JSON.stringify({ids:[trashId]})});
        _trashItems = null;
        renderTrashView();
      } catch(error) { notify(error.message); }
    }
    async function emptyTrash() {
      const ok = await confirmAction({
        title: t('trash.empty'),
        consequence: t('trash.empty_consequence'),
        recovery: t('trash.purge_recovery'),
        destructive: true,
        confirmLabel: t('trash.empty'),
      });
      if (!ok) return;
      try {
        const result = await api('/api/v2/library/trash/purge',{method:'POST',body:JSON.stringify({})});
        _trashItems = null;
        renderTrashView();
        notify(t('trash.emptied', {count: result.purged ?? 0}));
      } catch(error) { notify(error.message); }
    }
    function trashRowHTML(item) {
      const when = String(item.trashed_at || '').replace('T', ' ');
      const meta = [item.platform, when, (item.playlists || []).length ? t('trash.in_playlists', {names: item.playlists.join(', ')}) : ''].filter(Boolean).join(' · ');
      return `<div class="trash-row" data-trash-id="${escapeHtml(item.trash_id)}">
        <div class="trash-row-main"><strong>${escapeHtml(item.name || '')}</strong><span class="trash-meta">${escapeHtml(meta)}</span></div>
        <button type="button" class="icon-button" data-trash-restore="${escapeHtml(item.trash_id)}">${escapeHtml(t('trash.restore'))}</button>
        <button type="button" class="icon-button trash-danger" data-trash-purge="${escapeHtml(item.trash_id)}">${escapeHtml(t('trash.delete_forever'))}</button>
      </div>`;
    }
    function renderTrashView({fromScroll} = {}) {
      if (fromScroll) return; // the trash list is not virtualized; scroll repaints are no-ops here
      AppState.selectedId = null;
      selectedIds.clear();
      AppState.bulkMode = false;
      $('libraryTitle').textContent = t('trash.view');
      $('surpriseButton').disabled = true;
      $('grid').className = 'trash-wrap';
      $('grid').innerHTML = `<div class="trash-empty">${escapeHtml(t('common.loading'))}</div>`;
      loadTrashItems().then(items => {
        if (!isTrashView()) return; // user navigated away mid-fetch
        $('libraryMeta').textContent = t('trash.count', {count: items.length});
        const head = `<div class="trash-head"><span class="trash-meta">${escapeHtml(t('trash.retention'))}</span>${items.length ? `<button type="button" class="icon-button trash-danger" id="trashEmpty">${escapeHtml(t('trash.empty'))}</button>` : ''}</div>`;
        $('grid').innerHTML = items.length
          ? `${head}<div class="trash-list">${items.map(trashRowHTML).join('')}</div>`
          : `<div class="trash-empty"><h2>${escapeHtml(t('trash.view'))}</h2><p>${escapeHtml(t('trash.empty_state'))}</p></div>`;
        const emptyButton = $('trashEmpty');
        if (emptyButton) emptyButton.onclick = () => emptyTrash();
        $('grid').querySelectorAll('[data-trash-restore]').forEach(button => button.onclick = () => restoreTrashEntry(button.dataset.trashRestore));
        $('grid').querySelectorAll('[data-trash-purge]').forEach(button => {
          const item = items.find(entry => entry.trash_id === button.dataset.trashPurge);
          button.onclick = () => purgeTrashEntry(button.dataset.trashPurge, item?.name || '');
        });
      });
    }
    ensureTrashViewOption();
    document.addEventListener('localechange', () => {
      _continueLocaleGen += 1;
      invalidateContinueShelfCache();
      ensureTrashViewOption();
      // FE-60: the backlog dialogs are built once per session, so a language
      // change has to relabel them in place.
      retitleBacklogDialogs();
      render();
    });
    $('sidebarSearch').oninput = () => {
      if (dnaSearchMode() === 'smart') return; // Smart mode is handled by dna.js
      leaveActivePreset();
      AppState.activePlaylist = '';
      const query = $('sidebarSearch').value;
      scheduleSearch(() => {
        refreshSmartQuery(query);
        renderPlaylists();
        renderGrid();
      });
    };
    // Deferred past module evaluation: initDnaSearch reads AppState, which is
    // still uninitialized while this module loads inside the state.js import
    // cycle. A microtask runs after the module graph finishes evaluating.
    queueMicrotask(() => initDnaSearch());
    $('view').onchange = () => { leaveActivePreset(); AppState.activePlaylist = ''; renderPlaylists(); renderGrid(); };
    $('sort').onchange = () => {
      AppState.appSettings.list_sort = $('sort').value;
      AppState.appSettings.list_sort_dir = '';
      renderGrid();
      persistListSort();
    };
    // List-view header sorting (1.8.0): clicking a sortable column cycles its
    // direction; the sort select and the persisted setting stay in sync.
    let listSortApplied = false;
    function toggleListSort(key) {
      if ((AppState.appSettings.list_sort || 'title') === key) {
        AppState.appSettings.list_sort_dir = AppState.appSettings.list_sort_dir === 'reversed' ? '' : 'reversed';
      } else {
        AppState.appSettings.list_sort = key;
        AppState.appSettings.list_sort_dir = '';
      }
      $('sort').value = AppState.appSettings.list_sort;
      renderGrid();
      persistListSort();
    }
    function persistListSort() {
      api('/api/settings',{method:'POST',body:JSON.stringify({list_sort:AppState.appSettings.list_sort || 'title',list_sort_dir:AppState.appSettings.list_sort_dir || ''})}).catch(error => notify(error.message || 'Could not save the sort order.'));
    }
    function applyStoredSort() {
      if (listSortApplied) return;
      listSortApplied = true;
      const sort = $('sort');
      if (sort && AppState.appSettings.list_sort && sort.querySelector(`option[value="${CSS.escape(AppState.appSettings.list_sort)}"]`)) {
        sort.value = AppState.appSettings.list_sort;
      }
    }
    // ── Media lightbox (1.8.0): prev/next + counter + zoom for screenshots ──
    let lightbox = null; // {kind, sources:[url], index}
    function lightboxSources(game, kind) {
      if (kind === 'screenshot') return (game.available_screenshots || []).map(index => media(game, 'screenshot', index));
      return [media(game, kind)];
    }
    let mediaZoom = 1;
    let mediaInteger = false;
    let mediaFullscreenNoticeShown = false;
    const MEDIA_LABELS = { screenshot: 'Screenshot', cover: 'Box front', background: 'Background', clear_logo: 'Clear logo', fanart: 'Fanart', banner: 'Banner', icon: 'Icon', box_back: 'Box back', box_spine: 'Box spine', box_3d: '3D box', title_screen: 'Title screen', cart_front: 'Cart front', cart_back: 'Cart back', disc: 'Disc', advertisement: 'Advertisement', manual: 'Manual', poster: 'Poster', square: 'Square art' };
    function openLightbox(game, kind, index, { fullscreen = false } = {}) {
      const sources = lightboxSources(game, kind);
      if (!sources.length) return;
      lightbox = { kind, sources, index: Math.max(0, Math.min(index, sources.length - 1)) };
      $('mediaDialog').setAttribute('aria-label', t('media.label'));
      mediaZoom = 1;
      mediaInteger = false;
      renderLightbox();
      $('mediaDialog').showModal();
      if (fullscreen) toggleMediaFullscreen(true);
    }
    function applyMediaScale() {
      const dialog = $('mediaDialog');
      const image = dialog?.querySelector('#fullScreenshot');
      if (!image) return;
      const stage = dialog.querySelector('.media-stage');
      if (mediaInteger && image.naturalWidth) {
        const scale = integerScale(image.naturalWidth, image.naturalHeight, stage?.clientWidth || 0, stage?.clientHeight || 0);
        image.style.imageRendering = 'pixelated';
        image.style.transform = `scale(${scale})`;
        image.classList.remove('lightbox-zoom');
        $('mediaIntegerScale')?.setAttribute('aria-pressed', 'true');
        if ($('mediaIntegerScale')) $('mediaIntegerScale').textContent = `${scale}×`;
      } else {
        image.style.imageRendering = '';
        image.style.transform = mediaZoom === 1 ? '' : `scale(${mediaZoom})`;
        $('mediaIntegerScale')?.setAttribute('aria-pressed', 'false');
        if ($('mediaIntegerScale')) $('mediaIntegerScale').textContent = t('media.integer_scale');
      }
    }
    async function toggleMediaFullscreen(force) {
      const dialog = $('mediaDialog');
      if (!dialog) return;
      const want = force ?? (!dialog.classList.contains('is-maximized') && document.fullscreenElement !== dialog);
      try {
        if (want && document.fullscreenElement !== dialog) await dialog.requestFullscreen();
        else if (!want && document.fullscreenElement === dialog) await document.exitFullscreen();
      } catch {
        if (want) dialog.classList.add('is-maximized');
        if (!mediaFullscreenNoticeShown) {
          mediaFullscreenNoticeShown = true;
          notify(t('notify.app.library_fullscreen_unavailable'));
        }
      }
      if (!want) dialog.classList.remove('is-maximized');
      updateMediaFullscreenButton();
    }
    function updateMediaFullscreenButton() {
      const dialog = $('mediaDialog');
      const active = document.fullscreenElement === dialog || dialog?.classList.contains('is-maximized');
      const button = $('mediaFullscreen');
      if (button) {
        button.setAttribute('aria-pressed', String(active));
        button.textContent = active ? t('media.exit_fullscreen') : t('media.fullscreen');
      }
    }
    function renderLightbox() {
      const dialog = $('mediaDialog');
      if (!lightbox || !dialog) return;
      dialog.classList.toggle('has-single', lightbox.sources.length < 2);
      dialog.querySelectorAll('img').forEach(el => el.remove());
      const image = document.createElement('img');
      image.id = 'fullScreenshot';
      image.alt = lightbox.kind === 'screenshot' ? 'Game screenshot' : 'Game artwork';
      image.decoding = 'async';
      image.src = lightbox.sources[lightbox.index];
      image.onload = () => {
        const label = MEDIA_LABELS[lightbox.kind] || lightbox.kind;
        const meta = $('mediaDialogMeta');
        if (meta) meta.textContent = `${label} · ${t('media.page', {n: lightbox.index + 1, count: lightbox.sources.length})} · ${image.naturalWidth}×${image.naturalHeight}`;
        applyMediaScale();
      };
      image.onerror = () => { const meta = $('mediaDialogMeta'); if (meta) meta.textContent = t('media.unavailable'); };
      dialog.querySelector('.media-stage')?.append(image);
      const counter = dialog.querySelector('#mediaCounter');
      if (counter) counter.textContent = lightbox.sources.length > 1 ? `${lightbox.index + 1} / ${lightbox.sources.length}` : '';
      const meta = $('mediaDialogMeta');
      if (meta) meta.textContent = `${MEDIA_LABELS[lightbox.kind] || lightbox.kind} · ${t('media.page', {n: lightbox.index + 1, count: lightbox.sources.length})}`;
      applyMediaScale();
    }
    function lightboxStep(delta) {
      if (!lightbox || lightbox.sources.length < 2) return;
      lightbox.index = (lightbox.index + delta + lightbox.sources.length) % lightbox.sources.length;
      renderLightbox();
    }
    $('mediaDialog').addEventListener('keydown', event => {
      if (event.key === 'ArrowLeft') { event.preventDefault(); lightboxStep(-1); }
      else if (event.key === 'ArrowRight') { event.preventDefault(); lightboxStep(1); }
      else if (event.key === 'Escape' && document.fullscreenElement === $('mediaDialog')) { event.preventDefault(); toggleMediaFullscreen(false); }
      else if (event.key === '+' || event.key === '=') { event.preventDefault(); mediaZoom = Math.min(8, mediaZoom + 0.25); applyMediaScale(); }
      else if (event.key === '-') { event.preventDefault(); mediaZoom = Math.max(0.5, mediaZoom - 0.25); applyMediaScale(); }
      else if (event.key === '0') { event.preventDefault(); mediaZoom = 1; mediaInteger = false; applyMediaScale(); }
      else if (event.key === 'f' || (event.ctrlKey && (event.key === 'i' || event.key === 'I'))) { event.preventDefault(); toggleMediaFullscreen(); }
      else if (event.key === 'i' || event.key === 'I') { event.preventDefault(); mediaInteger = !mediaInteger; mediaZoom = 1; applyMediaScale(); }
    });
    $('mediaPrev').onclick = () => lightboxStep(-1);
    $('mediaNext').onclick = () => lightboxStep(1);
    $('mediaFullscreen').onclick = () => toggleMediaFullscreen();
    $('mediaIntegerScale').onclick = () => { mediaInteger = !mediaInteger; mediaZoom = 1; applyMediaScale(); };
    document.addEventListener('fullscreenchange', updateMediaFullscreenButton);
    $('mediaDialog').addEventListener('click', event => {
      if (event.target.tagName === 'IMG' && !mediaInteger) {
        event.target.classList.toggle('lightbox-zoom');
        mediaZoom = event.target.classList.contains('lightbox-zoom') ? 1.75 : 1;
      }
    });
    // load events do not bubble, so ratio tracking uses a capture-phase
    // listener on #grid that survives innerHTML rebuilds without re-attaching.
    $('grid').addEventListener('load', event => {
      const img = event.target;
      if (img.tagName === 'IMG' && img.dataset.gid) {
        img.classList.remove('cover-skeleton');
        img.classList.add('cover-loaded');
        recordCoverRatio(img);
      }
    }, true);
    // A cover that fails to load falls back to the title tile instead of leaving a shimmering hole.
    $('grid').addEventListener('error', event => {
      const img = event.target;
      if (img.tagName === 'IMG' && img.dataset.gid) img.closest('.cover')?.classList.add('cover-failed');
    }, true);
    $('grouping').onchange = async () => {
      const previous = AppState.appSettings.cover_grouping;
      AppState.appSettings.cover_grouping = $('grouping').value;
      if ($('groupingSetting')) $('groupingSetting').value = $('grouping').value;
      renderGrid();
      try {
        await api('/api/settings',{method:'POST',body:JSON.stringify({cover_grouping:AppState.appSettings.cover_grouping})});
      } catch (error) {
        // Roll back: a failed save used to look applied until the next launch.
        AppState.appSettings.cover_grouping = previous;
        $('grouping').value = previous ?? '';
        if ($('groupingSetting')) $('groupingSetting').value = previous ?? '';
        renderGrid();
        notify(error.message || 'Could not save the cover grouping.');
      }
    };
    if ($('esrbFilter')) $('esrbFilter').onchange = () => { leaveActivePreset(); renderGrid(); };
    const libraryPaneElement = document.querySelector('main.library');
    let scrollFramePending = false;
    if (libraryPaneElement) {
      // Coalesce raw scroll events into one render per animation frame: they
      // fire far faster than paint, and each renderGrid rewrites the whole
      // visible grid. The row-distance check drops renders that did not cross
      // a row boundary, and renders that do run skip the entrance animation.
      libraryPaneElement.addEventListener('scroll', () => {
        if (scrollFramePending) return;
        scrollFramePending = true;
        requestAnimationFrame(() => {
          scrollFramePending = false;
          const top = Math.max(0, libraryPaneElement.scrollTop - gridTopInPane());
          if (gridRowHeight && Math.abs(top - gridScrollTop) < gridRowHeight) return;
          gridScrollTop = top;
          renderGrid({fromScroll:true});
        });
      }, { passive: true });
      window.addEventListener('resize', () => { gridRowHeight = 0; applyDetailsLayout(); renderGrid(); });
    }
    $('viewToggleButton').onclick = async () => {
      const previous = AppState.appSettings.library_view || 'grid';
      AppState.appSettings.library_view = previous === 'list' ? 'grid' : 'list';
      if ($('libraryViewSetting')) $('libraryViewSetting').value = AppState.appSettings.library_view;
      applyLocaleStrings();
      renderGrid();
      try {
        await api('/api/settings',{method:'POST',body:JSON.stringify({library_view:AppState.appSettings.library_view})});
      } catch (error) {
        AppState.appSettings.library_view = previous;
        if ($('libraryViewSetting')) $('libraryViewSetting').value = previous;
        applyLocaleStrings();
        renderGrid();
        notify(error.message || 'Could not save the library view.');
      }
    };
    // F8: the only drop handlers in the project were on #dropZone, and nothing
    // prevented the default at document level. Two real consequences: dropping a
    // file from Explorer anywhere on the grid performed the browser's default
    // navigation and *lost the session*, and drag-selecting text in the search
    // box then releasing it over the drop zone opened the "enter the absolute
    // path" prompt, because the drop handler never checked dataTransfer.
    //
    // Guarding at the window is the only place that sees both. The guard is
    // passive -- it records that a real file drag is in progress and calls
    // preventDefault so the browser cannot navigate -- and only the #dropZone
    // handler acts on it, so an ordinary text selection is unaffected.
    let fileDragDepth = 0;
    const hasFiles = event => Array.from(event.dataTransfer?.types || []).includes('Files');
    window.addEventListener('dragenter', event => {
      if (!hasFiles(event)) return;
      fileDragDepth += 1;
      event.preventDefault();
      document.body.classList.add('file-drag-active');
    });
    window.addEventListener('dragover', event => {
      if (!hasFiles(event)) return;
      // Without preventDefault the drop event never fires and the browser
      // navigates to the file instead.
      event.preventDefault();
      event.dataTransfer.dropEffect = 'copy';
    });
    window.addEventListener('dragleave', event => {
      if (!hasFiles(event)) return;
      fileDragDepth = Math.max(0, fileDragDepth - 1);
      if (!fileDragDepth) document.body.classList.remove('file-drag-active');
    });
    window.addEventListener('drop', event => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      fileDragDepth = 0;
      document.body.classList.remove('file-drag-active');
    });
    if ($('dropZone')) {
      ['dragenter','dragover'].forEach(name => $('dropZone').addEventListener(name, event => { event.preventDefault(); $('dropZone').classList.add('active'); }));
      $('dropZone').addEventListener('dragleave', () => $('dropZone').classList.remove('active'));
      $('dropZone').addEventListener('drop', async event => {
        event.preventDefault();
        event.stopPropagation();
        $('dropZone').classList.remove('active');
        // F8: a text drag released over the drop zone also fires `drop`, and it
        // used to open the "enter the absolute path" prompt. Only a real file
        // transfer is an import.
        if (!hasFiles(event)) return;
        const folder = await nativePickFolder('Enter the absolute path of the folder to import.');
        if (folder) importDroppedFolder(folder.trim());
      });
      $('dropZone').onclick = () => importFolder();
    }
    bindDetailsResize();
    bindFilterDrawer();
    applyDetailsLayout();

// --- Artwork Doctor (F5) ---------------------------------------------------
// Bulk hygiene report plus a cancelable, undoable SteamGridDB fill job. The
// dialog is built in JS so the shared index.html stays untouched.
const ARTWORK_ISSUE_KEYS = {
  missing_cover: 'artwork_doctor.issue_missing_cover',
  missing_file: 'artwork_doctor.issue_missing_file',
  low_res: 'artwork_doctor.issue_low_res',
  wrong_aspect: 'artwork_doctor.issue_wrong_aspect',
  duplicate: 'artwork_doctor.issue_duplicate',
};
let artworkDoctorDialog = null;
let artworkDoctorReport = null;
let artworkDoctorJobId = '';
// FE-65: trips when the dialog closes so a background fix job stops redrawing a
// pane the user has already dismissed.
let artworkDoctorAbort = null;

function artworkIssueLabel(issue) {
  return t(ARTWORK_ISSUE_KEYS[issue] || 'artwork_doctor.issue_unknown');
}

function artworkIssueDetail(issue) {
  if (issue.issue === 'low_res') return `${issue.width}×${issue.height}`;
  if (issue.issue === 'wrong_aspect') return `${issue.aspect} → ${issue.expected_aspect}`;
  return issue.path || '';
}

function ensureArtworkDoctorDialog() {
  if (artworkDoctorDialog) return artworkDoctorDialog;
  artworkDoctorDialog = document.createElement('dialog');
  artworkDoctorDialog.id = 'artworkDoctorDialog';
  artworkDoctorDialog.className = 'detail-dialog artwork-doctor-dialog';
  artworkDoctorDialog.setAttribute('aria-modal', 'true');
  artworkDoctorDialog.innerHTML = `<div class="dialog-head"><h2>${escapeHtml(t('artwork_doctor.title'))}</h2><button type="button" class="icon-button" data-artwork-close aria-label="${escapeHtml(t('common.cancel'))}">×</button></div><div class="artwork-doctor-body" id="artworkDoctorBody"><p class="description">${escapeHtml(t('artwork_doctor.scanning'))}</p></div><div class="extras artwork-doctor-actions"><button type="button" class="icon-button" id="artworkDoctorRefresh">${escapeHtml(t('artwork_doctor.rescan'))}</button><button type="button" class="primary" id="artworkDoctorFix">${escapeHtml(t('artwork_doctor.fix_all'))}</button><button type="button" class="icon-button" id="artworkDoctorUndo">${escapeHtml(t('artwork_doctor.undo'))}</button></div>`;
  document.body.appendChild(artworkDoctorDialog);
  // FE-65: the close button and Escape must share one path, or the button skips the
  // focus restore closeDialog() performs.
  artworkDoctorDialog.querySelector('[data-artwork-close]').onclick = () => closeDialog(artworkDoctorDialog);
  artworkDoctorDialog.addEventListener('cancel', event => { event.preventDefault(); closeDialog(artworkDoctorDialog); });
  artworkDoctorDialog.addEventListener('close', () => {
    artworkDoctorAbort?.abort();
    artworkDoctorAbort = null;
  });
  $('artworkDoctorRefresh').onclick = () => renderArtworkDoctor();
  $('artworkDoctorFix').onclick = () => startArtworkFix();
  $('artworkDoctorUndo').onclick = () => undoArtworkBatch();
  return artworkDoctorDialog;
}

function renderArtworkReport(report) {
  const counts = report.counts || {};
  const chips = Object.entries(ARTWORK_ISSUE_KEYS).map(([issue, key]) => `
    <span class="artwork-count-chip" data-artwork-count="${escapeHtml(issue)}"><strong>${counts[issue] || 0}</strong> ${escapeHtml(t(key))}</span>
  `).join('');
  const issues = (report.issues || []).slice(0, 200).map(issue => `
    <li class="artwork-issue-row" data-artwork-issue="${escapeHtml(issue.issue)}" data-artwork-field="${escapeHtml(issue.field || '')}">
      <span class="artwork-issue-game">${escapeHtml(issue.name || issue.game_id || '')}</span>
      <span class="artwork-issue-label">${escapeHtml(artworkIssueLabel(issue))}</span>
      <span class="artwork-issue-detail">${escapeHtml(artworkIssueDetail(issue))}</span>
    </li>
  `).join('');
  const batches = report.batches || [];
  const attribution = report.provider_attribution ? `<p class="description">${escapeHtml(t('artwork_doctor.attribution', {provider: report.provider_attribution}))}</p>` : '';
  return `<p class="description">${escapeHtml(t('artwork_doctor.summary', {count: report.scanned ?? 0}))}</p>${attribution}<div class="artwork-doctor-counts">${chips}</div><div class="artwork-doctor-status" id="artworkDoctorStatus"></div><ul class="artwork-doctor-list">${issues || `<li class="description">${escapeHtml(t('artwork_doctor.empty'))}</li>`}</ul><p class="description" id="artworkDoctorLastBatch">${batches.length ? escapeHtml(t('artwork_doctor.last_batch', {batch: batches[0].batch_id, count: batches[0].count})) : ''}</p>`;
}

async function renderArtworkDoctor() {
  ensureArtworkDoctorDialog();
  if (!artworkDoctorDialog.open) openDialog(artworkDoctorDialog);
  const body = $('artworkDoctorBody');
  body.innerHTML = `<p class="description">${escapeHtml(t('artwork_doctor.scanning'))}</p>`;
  try {
    artworkDoctorReport = await api('/api/v2/steamgrid/hygiene/report');
  } catch (error) {
    body.innerHTML = `<p class="description">${escapeHtml(t('artwork_doctor.report_failed'))}</p>`;
    notify('error', error?.message || String(error));
    return;
  }
  body.innerHTML = renderArtworkReport(artworkDoctorReport);
}

// FE-68: `interrupted` (server restarted mid-batch) and `partial` (some entries
// failed) are terminal job states too. The old `state === 'error'` test reported
// both as a clean success with 0 applied.
function artworkFixOutcome(job) {
  const applied = job?.result?.applied ?? 0;
  switch (job?.state) {
    case 'cancelled':
    case 'cancelling':
      return ['warning', t('artwork_doctor.cancelled')];
    case 'interrupted':
      return ['error', t('artwork_doctor.interrupted')];
    case 'partial':
      return ['warning', t('artwork_doctor.partial', {count: applied})];
    case 'error':
    case 'missing':
      return ['error', t('artwork_doctor.fix_failed')];
    default:
      return ['success', t('artwork_doctor.fixed', {count: applied})];
  }
}

async function startArtworkFix() {
  const button = $('artworkDoctorFix');
  const status = $('artworkDoctorStatus');
  if (status) status.textContent = t('artwork_doctor.scanning');
  setButtonBusy(button, true, t('artwork_doctor.fixing', {done: 0, total: 0}));
  // FE-65: one controller per run, aborted by the dialog's `close` handler, so a
  // dismissed Artwork Doctor stops polling instead of writing into a dead pane.
  const controller = new AbortController();
  artworkDoctorAbort?.abort();
  artworkDoctorAbort = controller;
  try {
    const queued = await api('/api/v2/steamgrid/hygiene/fix', {method: 'POST', body: JSON.stringify({fields: ['cover']})});
    artworkDoctorJobId = queued.job_id;
    if (status) status.innerHTML = `<span id="artworkDoctorProgress">${escapeHtml(t('artwork_doctor.fixing', {done: 0, total: 0}))}</span> <button type="button" class="icon-button" id="artworkDoctorCancel">${escapeHtml(t('common.cancel'))}</button>`;
    $('artworkDoctorCancel')?.addEventListener('click', async () => {
      try { await api('/api/v2/jobs/cancel', {method: 'POST', body: JSON.stringify({job_id: artworkDoctorJobId})}); } catch { /* job may have finished */ }
    });
    // FE-65: the shared watcher pages through `/api/v2/jobs` (a 100-row page hid
    // the job on a busy queue) and honours the abort signal.
    const job = await waitForJob(queued.job_id, {
      signal: controller.signal,
      onProgress: progress => {
        const el = $('artworkDoctorProgress') || $('artworkDoctorStatus');
        if (el) el.textContent = t('artwork_doctor.fixing', {done: progress?.current ?? 0, total: progress?.total ?? 0});
      },
    });
    if (job?.aborted || controller.signal.aborted) return;
    notify(...artworkFixOutcome(job));
    await refresh();
    // The user may have closed the pane while the library refreshed; reopening it
    // here would undo the dismissal.
    if (controller.signal.aborted) return;
    await renderArtworkDoctor();
  } catch (error) {
    if (controller.signal.aborted) return;
    notify('error', error?.message || String(error));
  } finally {
    if (artworkDoctorAbort === controller) artworkDoctorAbort = null;
    setButtonBusy(button, false);
  }
}

async function undoArtworkBatch() {
  const batch = artworkDoctorReport?.batches?.[0];
  if (!batch) {
    notify('warning', t('artwork_doctor.no_batch'));
    return;
  }
  try {
    const result = await api('/api/v2/steamgrid/hygiene/undo', {method: 'POST', body: JSON.stringify({batch_id: batch.batch_id})});
    notify('success', t('artwork_doctor.undone', {count: (result.restored || []).length}));
    await refresh();
    await renderArtworkDoctor();
  } catch (error) {
    notify('error', error?.message || String(error));
  }
}

function openArtworkDoctor() {
  renderArtworkDoctor();
}

// Readiness badges come from the cached Launch Audit. The map is refetched when an
// audit finishes and when the library's size changes, because the server withholds
// the statuses of a report that no longer describes the library. A failed fetch
// shows no badges rather than stale ones.
let launchReadinessCount = -1;
async function refreshLaunchReadiness() {
  try {
    const result = await api('/api/v2/launch/audit/status');
    AppState.launchReadiness = result.statuses || {};
  } catch {
    AppState.launchReadiness = {};
  }
  renderGrid();
}
document.addEventListener('app:launch-audit-loaded', refreshLaunchReadiness);
// A background audit (the scheduled run) finishes without the panel open; the grid still needs the new report.
subscribe('job.finished', event => {
  let payload;
  try { payload = JSON.parse(event.data); } catch { return; }
  if (payload?.name === 'launch-audit') refreshLaunchReadiness();
});
document.addEventListener('app:state-refreshed', () => {
  if (AppState.games.length === launchReadinessCount) return;
  launchReadinessCount = AppState.games.length;
  refreshLaunchReadiness();
});
document.addEventListener('app:palette-artwork-doctor', () => openArtworkDoctor());

// ── Missing-file repair wizard ─────────────────────────────────────────
// Health already reports missing paths; this dialog fixes records. Preview and
// apply both send the picked folder (never raw paths), so the server re-plans
// and the transaction only writes targets that matched inside the folder.
let repairDialog = null;
let repairScanItems = [];
let repairMatches = [];
let repairAmbiguous = [];
let repairUnmatched = [];
let repairFolder = '';
// Set when the wizard opens from one Launch Check group; the scan is then limited to its games.
let repairScopeGroup = '';
const repairSelected = new Set();
const repairAmbiguousChoices = new Map();

function renderMissingFilesBanner(visible) {
  const banner = $('missingFilesBanner');
  if (!banner) return;
  const show = $('view')?.value === 'missing' && visible.length > 0 && !isTrashView();
  banner.hidden = !show;
  if (!show) return;
  const textEl = $('missingFilesBannerText');
  if (textEl) textEl.textContent = t('library.missing_banner_text', { count: visible.length });
  const repairBtn = $('missingBannerRepair');
  if (repairBtn) repairBtn.onclick = () => openRepairWizard();
  const dupesBtn = $('missingBannerDuplicates');
  if (dupesBtn) dupesBtn.onclick = () => openDuplicatesDialog();
}

function repairPairKey(item) { return `${item.id}:${item.field}`; }

function repairKindLabel(kind) {
  return kind === 'media' ? t('repair.kind_media') : t('repair.kind_game');
}

let coreDialog = null;

function ensureCoreDialog() {
  if (coreDialog) return coreDialog;
  coreDialog = document.createElement('dialog');
  coreDialog.id = 'coreDialog';
  coreDialog.className = 'detail-dialog core-dialog';
  coreDialog.setAttribute('aria-modal', 'true');
  coreDialog.innerHTML = `<div class="dialog-head"><h2>${escapeHtml(t('library.core.title'))}</h2><button type="button" class="icon-button" data-core-close aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="core-body" id="coreBody"></div>`;
  document.body.appendChild(coreDialog);
  coreDialog.querySelector('[data-core-close]').onclick = () => closeDialog(coreDialog);
  coreDialog.addEventListener('cancel', event => { event.preventDefault(); closeDialog(coreDialog); });
  return coreDialog;
}

// Lists the RetroArch cores installed here and sets the one this game launches with.
// The Doctor passes onSet, which re-runs its own checks against the fresh game record.
async function openCorePicker(game, missing, onSet) {
  const dialog = ensureCoreDialog();
  const body = $('coreBody');
  if (!dialog.open) openDialog(dialog);
  body.innerHTML = `<p class="description">${escapeHtml(t('library.core.loading'))}</p>`;
  let cores;
  try {
    cores = (await api('/api/v2/launch/cores')).cores || [];
  } catch (error) {
    body.innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
    return;
  }
  const intro = `<p class="description">${escapeHtml(t('library.core.intro', { core: missing || game.name || '' }))}</p>`;
  const rows = cores.map(core => {
    const where = core.location === 'flatpak' ? t('library.core.location_flatpak') : t('library.core.location_system');
    return `<button type="button" class="metadata-result icon-button" data-core-pick="${escapeHtml(core.name)}"><strong>${escapeHtml(core.name)}</strong> <span class="description">${escapeHtml(where)}</span></button>`;
  }).join('');
  body.innerHTML = intro
    + `<div class="repair-list">${rows || `<p class="description">${escapeHtml(t('library.core.none'))}</p>`}</div>`
    + `<div class="extras"><button type="button" class="icon-button" data-core-default>${escapeHtml(t('library.core.default'))}</button></div>`;
  body.querySelectorAll('[data-core-pick]').forEach(button => button.onclick = () => setGameCore(game, button.dataset.corePick, dialog, onSet));
  body.querySelector('[data-core-default]').onclick = () => setGameCore(game, '', dialog, onSet);
}

async function setGameCore(game, core, dialog, onSet) {
  try {
    await api('/api/v2/launch/core', {method: 'POST', body: JSON.stringify({game_id: game.game_id, core})});
  } catch (error) {
    notify(error.message);
    return;
  }
  closeDialog(dialog);
  await refresh();
  const fresh = AppState.games.find(item => String(item.game_id) === String(game.game_id)) || game;
  notify(core ? t('notify.library.core_set', { core }) : t('notify.library.core_default'));
  if (onSet) onSet(fresh);
}

function ensureRepairDialog() {
  if (repairDialog) return repairDialog;
  repairDialog = document.createElement('dialog');
  repairDialog.id = 'repairDialog';
  repairDialog.className = 'detail-dialog repair-dialog';
  repairDialog.setAttribute('aria-modal', 'true');
  repairDialog.innerHTML = `<div class="dialog-head"><h2>${escapeHtml(t('repair.title'))}</h2><button type="button" class="icon-button" data-repair-close aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="repair-body" id="repairBody"></div><div class="extras repair-actions"><button type="button" class="icon-button" id="repairFind">${escapeHtml(t('repair.find_folder'))}</button><button type="button" class="primary" id="repairApply" disabled>${escapeHtml(t('repair.apply', {count: 0}))}</button></div>`;
  document.body.appendChild(repairDialog);
  repairDialog.querySelector('[data-repair-close]').onclick = () => closeDialog(repairDialog);
  repairDialog.addEventListener('cancel', event => { event.preventDefault(); closeDialog(repairDialog); });
  $('repairFind').onclick = () => pickRepairFolder();
  $('repairApply').onclick = () => applyRepairPlan();
  return repairDialog;
}

function updateRepairApplyState() {
  const button = $('repairApply');
  if (!button) return;
  const matchCount = repairMatches.filter(item => repairSelected.has(repairPairKey(item))).length;
  const ambCount = repairAmbiguous.filter(item => Boolean(repairAmbiguousChoices.get(repairPairKey(item)))).length;
  const count = matchCount + ambCount;
  button.disabled = !count;
  button.textContent = t('repair.apply', {count});
}

function renderRepairBody() {
  const body = $('repairBody');
  if (!body) return;
  const parts = [];
  if (repairScopeGroup) parts.push(`<p class="description">${escapeHtml(t('repair.scoped'))}</p>`);
  if (!repairScanItems.length) {
    parts.push(`<p class="description">${escapeHtml(t('repair.empty'))}</p>`);
  } else {
    parts.push(`<p class="description">${escapeHtml(t('repair.summary', {count: repairScanItems.length}))}${repairFolder ? ` · ${escapeHtml(repairFolder)}` : ''}</p>`);
  }
  if (repairFolder) {
    parts.push(`<p class="description">${escapeHtml(t('repair.matches', {count: repairMatches.length}))} · ${escapeHtml(t('repair.unmatched', {count: repairUnmatched.length}))} · ${escapeHtml(t('repair.ambiguous', {count: repairAmbiguous.length}))}</p>`);
  }
  const rows = (repairFolder ? repairMatches : repairScanItems).map(item => {
    const key = repairPairKey(item);
    const checked = repairSelected.has(key) ? ' checked' : '';
    const target = repairFolder && item.path ? `<span class="repair-target">${escapeHtml(item.relative || item.path)}</span>` : '';
    return `<label class="repair-row"><input type="checkbox" data-repair-pick="${escapeHtml(key)}"${checked}><span class="repair-row-main"><strong>${escapeHtml(item.name || item.game_id || '')}</strong><small>${escapeHtml(repairKindLabel(item.kind))} · ${escapeHtml(item.field)}</small><small class="repair-from">${escapeHtml(item.from || item.path || '')}${target ? ` → ${target}` : ''}</small></span></label>`;
  });
  if (repairAmbiguous.length) {
    rows.push(`<p class="description">${escapeHtml(t('repair.ambiguous_hint'))}</p>`);
    for (const item of repairAmbiguous) {
      const key = repairPairKey(item);
      const picked = repairAmbiguousChoices.get(key) || '';
      const options = (item.choices || []).map(choice => `<option value="${escapeHtml(choice.path)}"${choice.path === picked ? ' selected' : ''}>${escapeHtml(choice.relative || choice.path)}</option>`).join('');
      rows.push(`<div class="repair-row repair-row-ambiguous"><span class="repair-row-main"><strong>${escapeHtml(item.name || item.game_id || '')}</strong><small>${escapeHtml(repairKindLabel(item.kind))} · ${escapeHtml(item.field)}</small><small class="repair-from">${escapeHtml(item.from || item.path || '')}</small><select class="repair-ambiguous-select" data-repair-ambiguous="${escapeHtml(key)}" aria-label="${escapeHtml(t('repair.choose_target', { name: item.name || item.game_id || '' }))}"><option value="">${escapeHtml(t('repair.skip_option'))}</option>${options}</select></span></div>`);
    }
  }
  parts.push(`<div class="repair-list">${rows.join('') || `<p class="description">${escapeHtml(t('repair.empty'))}</p>`}</div>`);
  body.innerHTML = parts.join('');
  body.querySelectorAll('[data-repair-pick]').forEach(input => input.onchange = () => {
    input.checked ? repairSelected.add(input.dataset.repairPick) : repairSelected.delete(input.dataset.repairPick);
    updateRepairApplyState();
  });
  body.querySelectorAll('[data-repair-ambiguous]').forEach(select => select.onchange = () => {
    if (select.value) repairAmbiguousChoices.set(select.dataset.repairAmbiguous, select.value);
    else repairAmbiguousChoices.delete(select.dataset.repairAmbiguous);
    updateRepairApplyState();
  });
  updateRepairApplyState();
}

async function scanRepair() {
  try {
    const query = repairScopeGroup ? `?audit_group=${encodeURIComponent(repairScopeGroup)}` : '';
    const result = await api(`/api/v2/library/repair${query}`);
    repairScanItems = result.items || [];
  } catch (error) {
    repairScanItems = [];
    notify('error', error?.message || String(error));
  }
  repairMatches = [];
  repairAmbiguous = [];
  repairUnmatched = [];
  repairFolder = '';
  repairSelected.clear();
  repairAmbiguousChoices.clear();
  repairScanItems.forEach(item => repairSelected.add(repairPairKey(item)));
  renderRepairBody();
}

async function pickRepairFolder() {
  const folder = await nativePickFolder(t('repair.find_folder'));
  if (!folder) return;
  const button = $('repairFind');
  setButtonBusy(button, true);
  try {
    const plan = await api('/api/v2/library/repair/preview', {method: 'POST', body: JSON.stringify({folder, include_media: true, audit_group: repairScopeGroup})});
    repairFolder = plan.folder || folder;
    repairMatches = plan.matches || [];
    repairAmbiguous = plan.ambiguous || [];
    repairUnmatched = plan.unmatched || [];
    repairSelected.clear();
    repairAmbiguousChoices.clear();
    repairMatches.forEach(item => repairSelected.add(repairPairKey(item)));
    renderRepairBody();
    if (!repairMatches.length && !repairAmbiguous.length) notify('warning', t('repair.no_matches'));
  } catch (error) {
    notify('error', error?.message || String(error));
  } finally {
    setButtonBusy(button, false);
  }
}

async function applyRepairPlan() {
  const selection = repairMatches
    .filter(item => repairSelected.has(repairPairKey(item)))
    .map(item => [item.id, item.field]);
  const manualPicks = repairAmbiguous
    .map(item => ({ item, newPath: repairAmbiguousChoices.get(repairPairKey(item)) || '' }))
    .filter(entry => Boolean(entry.newPath));
  if (!repairFolder || (!selection.length && !manualPicks.length)) return;
  const button = $('repairApply');
  setButtonBusy(button, true);
  try {
    let totalUpdated = 0;
    let totalSkipped = 0;
    if (selection.length) {
      // Dry-run first: the transaction re-validates, and skipped rows are reported
      // instead of silently overwriting edits made since the preview.
      const result = await api('/api/v2/library/repair/apply', {method: 'POST', body: JSON.stringify({folder: repairFolder, include_media: true, selection, audit_group: repairScopeGroup})});
      totalUpdated += Number(result.updated) || 0;
      totalSkipped += result.skipped?.length || 0;
    }
    if (manualPicks.length) {
      const gameSelections = manualPicks
        .filter(({ item }) => item.kind !== 'media' && item.field === 'path')
        .map(({ item, newPath }) => ({ game_id: String(item.game_id ?? item.id), new_path: newPath }));
      const mediaSkipped = manualPicks.length - gameSelections.length;
      totalSkipped += mediaSkipped;
      if (gameSelections.length) {
        const relinkResult = await api('/api/v2/import/relink', {method: 'POST', body: JSON.stringify({selections: gameSelections})});
        totalUpdated += Number(relinkResult.relinked) || 0;
        totalSkipped += Number(relinkResult.skipped) || 0;
      }
    }
    if (totalUpdated) notify('success', t('repair.applied', {count: totalUpdated}));
    else notify('info', t('repair.nothing_applied'));
    if (totalSkipped) notify('warning', t('repair.skipped', {count: totalSkipped}));
    await refresh();
    await scanRepair();
  } catch (error) {
    notify('error', error?.message || String(error));
  } finally {
    setButtonBusy(button, false);
  }
}

export function openRepairWizard(options = {}) {
  repairScopeGroup = String(options.auditGroup || '');
  ensureRepairDialog();
  if (!repairDialog.open) openDialog(repairDialog);
  $('repairBody').innerHTML = `<p class="description">${escapeHtml(t('repair.scanning'))}</p>`;
  scanRepair();
}

// ── Duplicate detection & merge ────────────────────────────────────────
let duplicatesDialog = null;
let duplicateGroups = [];

function ensureDuplicatesDialog() {
  if (duplicatesDialog) return duplicatesDialog;
  duplicatesDialog = document.createElement('dialog');
  duplicatesDialog.id = 'duplicatesDialog';
  duplicatesDialog.className = 'detail-dialog duplicates-dialog';
  duplicatesDialog.setAttribute('aria-modal', 'true');
  duplicatesDialog.innerHTML = `<div class="dialog-head"><h2>${escapeHtml(t('duplicates.title'))}</h2><button type="button" class="icon-button" data-duplicates-close aria-label="${escapeHtml(t('common.close'))}">×</button></div><div class="duplicates-body" id="duplicatesBody"></div>`;
  document.body.appendChild(duplicatesDialog);
  duplicatesDialog.querySelector('[data-duplicates-close]').onclick = () => closeDialog(duplicatesDialog);
  duplicatesDialog.addEventListener('cancel', event => { event.preventDefault(); closeDialog(duplicatesDialog); });
  return duplicatesDialog;
}

const DUPLICATE_KIND_KEYS = {identity: 'duplicates.kind_identity', path: 'duplicates.kind_path', title: 'duplicates.kind_title'};

function renderDuplicateGroups() {
  const body = $('duplicatesBody');
  if (!body) return;
  if (!duplicateGroups.length) {
    body.innerHTML = `<p class="description">${escapeHtml(t('duplicates.empty'))}</p>`;
    return;
  }
  body.innerHTML = `<p class="description">${escapeHtml(t('duplicates.summary', {count: duplicateGroups.length}))}</p>` +
    duplicateGroups.map((group, index) => `
      <section class="duplicate-group" data-duplicate-group="${index}">
        <h3>${escapeHtml(t(DUPLICATE_KIND_KEYS[group.kind] || 'duplicates.title'))}</h3>
        <div class="duplicate-rows">${group.games.map(game => `<div class="duplicate-row"><strong>${escapeHtml(game.name || '')}</strong><small>${escapeHtml(game.platform || '')} · ${escapeHtml(game.path || '')}</small><small>${escapeHtml(t('duplicates.row_stats', {sessions: game.sessions || 0, hours: (Number(game.playtime_seconds || 0) / 3600).toFixed(1)}))}</small></div>`).join('')}</div>
        <button type="button" class="icon-button" data-duplicate-merge="${index}">${escapeHtml(t('duplicates.merge'))}</button>
      </section>`).join('');
  body.querySelectorAll('[data-duplicate-merge]').forEach(button => {
    button.onclick = () => mergeDuplicateGroup(duplicateGroups[Number(button.dataset.duplicateMerge)], button);
  });
}

async function loadDuplicates() {
  try {
    const result = await api('/api/v2/library/duplicates');
    duplicateGroups = result.groups || [];
  } catch (error) {
    duplicateGroups = [];
    notify('error', error?.message || String(error));
  }
  renderDuplicateGroups();
}

async function mergeDuplicateGroup(group, trigger) {
  if (!group) return;
  setButtonBusy(trigger, true);
  try {
    const plan = await api('/api/v2/library/duplicates/preview', {method: 'POST', body: JSON.stringify({ids: group.games.map(game => game.id)})});
    const primary = plan.primary || {};
    const ok = await confirmAction({
      title: t('duplicates.preview'),
      target: primary.name || '',
      message: t('duplicates.primary', {name: primary.name || ''}),
      consequence: t('duplicates.absorbed', {count: (plan.absorbed || []).length}),
      retained: t('duplicates.changes', {count: (plan.changed_fields || []).length}),
      recovery: t('duplicates.restore_hint'),
      destructive: true,
      confirmLabel: t('duplicates.merge'),
    });
    if (!ok) return;
    const result = await api('/api/v2/library/duplicates/merge', {method: 'POST', body: JSON.stringify({ids: group.games.map(game => game.id)})});
    notify('success', t('duplicates.merged', {count: result.merged || 0}));
    await refresh();
    await loadDuplicates();
  } catch (error) {
    notify('error', t('duplicates.failed'));
  } finally {
    setButtonBusy(trigger, false);
  }
}

export function openDuplicatesDialog() {
  ensureDuplicatesDialog();
  if (!duplicatesDialog.open) openDialog(duplicatesDialog);
  $('duplicatesBody').innerHTML = `<p class="description">${escapeHtml(t('duplicates.scanning'))}</p>`;
  loadDuplicates();
}

document.addEventListener('app:open-repair-wizard', () => openRepairWizard());
document.addEventListener('app:open-duplicates', () => openDuplicatesDialog());

export { refresh, render, renderGrid, renderDetails, renderPlaylists, renderFilterPresets, renderPlatformCategories, renderPlatforms, renderQueryChips, selectGame, favorite, updateGameStatus, removeGame, launchExtra, loadRelated, isVirtualEnabled, getSearchWorker, workerSearch, searchWithFallback, verifyWorkerParity, ensureVirtualObserver, visibleGameIds, focusGameIndex, focusSelectedGame, gridMetrics, isTrashView, renderTrashView, showTrashUndoToast, restoreTrashEntry, exportStoryPng, pinGameToContinue, unpinGameFromContinue, launchResumeCheckpoint, launchBookmarkSnapshot, isGamePinned, pinnedMomentForGame, getDerivedContinueShelf, isRestrictedContext, isHistoryTrackingEnabled, shelfSourceLabel };
