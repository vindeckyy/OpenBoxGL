/* Pure Continue shelf selector and bookmark/recap helpers (3.2 Work Package D).
 *
 * DOM-free and side-effect-free so both desktop (`library.js`), Big Box
 * (`bigbox.js`), recap (`recap.js`), and Node unit tests (`tests/js/continue_shelf.test.mjs`)
 * share the exact same selection, eligibility, edge-state, and date rules.
 */

export const MAX_CONTINUE_PINS = 3;
export const MAX_CONTINUE_ITEMS = 6;

const VALID_OUTCOME_STATUSES = new Set([
  'off',
  'skipped',
  'running',
  'saved',
  'no_saves',
  'partial',
  'failed',
  'cancelled',
  'unknown',
]);

/**
 * Resolve `discovery.continue_playing` indexes against the `games` array from
 * the SAME `/api/v2/library` response and immediately convert them to distinct
 * stable `game_id` strings. Never returns numeric array indexes.
 *
 * @param {Array<Record<string, any>>} games
 * @param {Record<string, any> | null | undefined} discovery
 * @returns {string[]}
 */
export function resolveDiscoveryContinueIds(games, discovery) {
  const list = Array.isArray(discovery?.continue_playing) ? discovery.continue_playing : [];
  if (!list.length || !Array.isArray(games) || !games.length) return [];
  const seen = new Set();
  const out = [];
  for (const entry of list) {
    let game = null;
    if (typeof entry === 'number' && Number.isInteger(entry) && entry >= 0 && entry < games.length) {
      game = games[entry];
    } else if (entry && typeof entry === 'object' && typeof entry.game_id === 'string') {
      game = games.find(g => g && String(g.game_id || '').trim() === entry.game_id.trim()) || null;
    } else if (typeof entry === 'string' && entry.trim()) {
      const trimmed = entry.trim();
      game = games.find(g => g && String(g.game_id || '').trim() === trimmed) || null;
    }
    if (!game || game.hidden) continue;
    const gid = String(game.game_id || '').trim();
    if (!gid || seen.has(gid)) continue;
    seen.add(gid);
    out.push(gid);
  }
  return out;
}

/**
 * Classify one game's launch/remedy availability on the Continue shelf.
 *
 * - Running games get `running` (never offer another launch).
 * - Unconfigured shelf entries get `setup_launch` on desktop (`desktop_only` in Big Box).
 * - Uninstalled supported store titles (Steam / Gameyfin) get `install`.
 * - Disconnected drives / missing files get `locate` on desktop (`desktop_only` in Big Box).
 * - Ready games get `play`.
 *
 * @param {Record<string, any>} game
 * @param {{ runningGameIds?: Set<string>, isBigBox?: boolean }} [opts]
 */
export function classifyShelfAvailability(game, { runningGameIds = new Set(), isBigBox = false } = {}) {
  const gid = String(game?.game_id || '').trim();
  if (gid && runningGameIds.has(gid)) {
    return { availability: 'running', action: 'running', playable: false, running: true, autoEligible: true };
  }
  if (game?.manual_entry) {
    return {
      availability: 'shelf_entry',
      action: isBigBox ? 'desktop_only' : 'setup_launch',
      playable: false,
      running: false,
      autoEligible: false,
    };
  }
  const installable = Boolean(game?.steam_installable || (game?.gameyfin_id && !game?.store_installed));
  if (installable) {
    return { availability: 'installable', action: 'install', playable: false, running: false, autoEligible: true };
  }
  if (game?.store_installed === false && !game?.path_exists) {
    return {
      availability: 'unavailable',
      action: isBigBox ? 'desktop_only' : 'locate',
      playable: false,
      running: false,
      autoEligible: false,
    };
  }
  const pathMissing = game?.path_exists === false && game?.store_installed !== true;
  if (pathMissing) {
    return {
      availability: 'missing_path',
      action: isBigBox ? 'desktop_only' : 'locate',
      playable: false,
      running: false,
      autoEligible: false,
    };
  }
  return { availability: 'playable', action: 'play', playable: true, running: false, autoEligible: true };
}

function hasAnyFilterEntries(record) {
  if (!record || typeof record !== 'object') return false;
  for (const val of Object.values(record)) {
    if (Array.isArray(val)) {
      if (val.length > 0) return true;
    } else if (val !== undefined && val !== null && val !== '' && val !== false) {
      return true;
    }
  }
  return false;
}

/**
 * Determine whether the desktop Continue shelf (`#homeHero`) should be shown.
 *
 * Shown ONLY in unfiltered All games when not dismissed, library is non-empty,
 * at least one eligible item exists, and not in Museum / kiosk / attract mode.
 */
export function shouldShowDesktopContinueShelf({
  dismissed = false,
  gamesCount = 0,
  itemsCount = 0,
  restricted = false,
  view = 'all',
  platform = 'all',
  platformCategory = 'all',
  activePlaylist = '',
  activeFilterPreset = '',
  bulkMode = false,
  searchQuery = '',
  esrbFilter = '',
  sourceFilter = '',
  explorerRules = null,
  smartFilterRules = null,
  filterExclusions = null,
  importBatchId = '',
  isTrash = false,
} = {}) {
  if (dismissed || restricted) return false;
  if (gamesCount <= 0 || itemsCount <= 0) return false;
  if (view !== 'all') return false;
  if (platform !== 'all' || platformCategory !== 'all') return false;
  if (activePlaylist || activeFilterPreset || bulkMode || isTrash) return false;
  if (String(searchQuery || '').trim()) return false;
  if (String(esrbFilter || '').trim() || String(sourceFilter || '').trim()) return false;
  if (String(importBatchId || '').trim()) return false;
  if (hasAnyFilterEntries(explorerRules)) return false;
  if (hasAnyFilterEntries(smartFilterRules)) return false;
  if (hasAnyFilterEntries(filterExclusions)) return false;
  return true;
}

/**
 * Pure shared selector used by both Desktop and Big Box.
 *
 * Produces up to 6 distinct stable `game_id`s: up to 3 deliberate user pins in
 * pin order + fill from `discoveryIds` (already resolved against the same
 * response's `games`), excluding duplicates, hidden games, and Big Box hidden
 * platforms/categories/games.
 *
 * - Restricted contexts (Museum / kiosk / attract) return an empty list.
 * - History-off shows ONLY deliberate pins with `hideRecency: true`.
 * - Intentional pins are preserved even when unavailable (with a remedy);
 *   unavailable automatic suggestions are hidden.
 * - Older servers missing `continue_shelf` set `serverSupportsPins: false`
 *   and fall back to simple Play-only suggestions.
 */
export function selectContinueShelf({
  games = [],
  continueShelf = undefined,
  discovery = null,
  discoveryIds = null,
  historyEnabled = true,
  isBigBox = false,
  hiddenPlatforms = [],
  hiddenCategories = [],
  platformCategoryFor = null,
  runningGames = [],
  restricted = false,
} = {}) {
  const serverSupportsPins = Boolean(
    continueShelf && typeof continueShelf === 'object' && Array.isArray(continueShelf.pins),
  );
  const revision = serverSupportsPins && Number.isInteger(continueShelf.revision) && continueShelf.revision >= 0
    ? continueShelf.revision
    : 0;
  const hideRecency = historyEnabled === false;

  if (restricted) {
    return {
      items: [],
      revision,
      pins: [],
      serverSupportsPins,
      hideRecency: true,
      restricted: true,
    };
  }

  const gamesById = new Map();
  for (const game of Array.isArray(games) ? games : []) {
    if (!game || typeof game !== 'object') continue;
    const gid = String(game.game_id || '').trim();
    if (gid && !gamesById.has(gid)) gamesById.set(gid, game);
  }

  const runningGameIds = new Set();
  for (const session of Array.isArray(runningGames) ? runningGames : []) {
    // FE-115: `game_id` is the stable id on the Rust backend but the *row index*
    // on the Python one (pkg/state/launch.py), where the identity travels in
    // `stable_game_id`. Matching only `game_id` meant no session ever matched a
    // game there, so the shelf never showed "Running".
    const stable = String(session?.stable_game_id || '').trim();
    const legacy = String(session?.game_id || '').trim();
    const key = stable || (legacy && !/^\d+$/.test(legacy) ? legacy : '');
    if (key) runningGameIds.add(key);
  }

  const hiddenPlatformSet = new Set(Array.isArray(hiddenPlatforms) ? hiddenPlatforms : []);
  const hiddenCategorySet = new Set(Array.isArray(hiddenCategories) ? hiddenCategories : []);

  const isVisible = game => {
    if (!game || game.hidden) return false;
    if (isBigBox) {
      if (game.hide_in_bigbox) return false;
      const plat = game.platform || 'Unspecified';
      if (hiddenPlatformSet.has(plat)) return false;
      const cat = typeof platformCategoryFor === 'function'
        ? platformCategoryFor(game)
        : (game.platform_category || '');
      if (cat && hiddenCategorySet.has(cat)) return false;
    }
    return true;
  };

  const items = [];
  const seen = new Set();
  const normalizedPins = [];

  if (serverSupportsPins) {
    for (const rawPin of continueShelf.pins) {
      if (normalizedPins.length >= MAX_CONTINUE_PINS) break;
      if (!rawPin || typeof rawPin !== 'object') continue;
      const gid = String(rawPin.game_id || '').trim();
      if (!gid || seen.has(gid)) continue;
      const game = gamesById.get(gid);
      if (!game) continue;
      const momentId = typeof rawPin.moment_id === 'string' ? rawPin.moment_id.trim() : '';
      const momentMissing = Boolean(rawPin.moment_missing);
      normalizedPins.push({ game_id: gid, ...(momentId ? { moment_id: momentId } : {}), ...(momentMissing ? { moment_missing: true } : {}) });
      if (!isVisible(game)) continue;
      seen.add(gid);
      const status = classifyShelfAvailability(game, { runningGameIds, isBigBox });
      items.push({
        gameId: gid,
        game,
        pinned: true,
        momentId,
        momentMissing,
        ...status,
      });
    }
  }

  if (!hideRecency && items.length < MAX_CONTINUE_ITEMS) {
    let autoIds = [];
    if (Array.isArray(discoveryIds)) {
      autoIds = discoveryIds;
    } else if (discovery && Array.isArray(discovery.continue_playing)) {
      autoIds = resolveDiscoveryContinueIds(games, discovery);
    } else if (!serverSupportsPins) {
      // Legacy fallback when talking to an older 3.1 server that omitted both
      // continue_shelf and discovery.
      autoIds = (Array.isArray(games) ? games : [])
        .filter(g => g && g.last_played && !g.hidden && g.game_id)
        .sort((a, b) => String(b.last_played || '').localeCompare(String(a.last_played || '')))
        .map(g => String(g.game_id).trim());
    }

    for (const rawId of autoIds) {
      if (items.length >= MAX_CONTINUE_ITEMS) break;
      const gid = String(rawId || '').trim();
      if (!gid || seen.has(gid)) continue;
      const game = gamesById.get(gid);
      if (!game || !isVisible(game)) continue;
      const status = classifyShelfAvailability(game, { runningGameIds, isBigBox });
      if (!status.autoEligible) continue;
      seen.add(gid);
      items.push({
        gameId: gid,
        game,
        pinned: false,
        momentId: '',
        momentMissing: false,
        ...status,
      });
    }
  }

  return {
    items,
    revision,
    pins: normalizedPins,
    serverSupportsPins,
    hideRecency,
    restricted: false,
  };
}

/**
 * True ONLY when `/api/v2/resume/status` reports a valid, non-stale capture
 * with a confirmed `capture_id`. Never returns true for PC games or stale states.
 */
export function isResumeCheckpointReady(status) {
  return Boolean(
    status
    && status.enabled === true
    && status.capable === true
    && status.available === true
    && !status.stale
    && status.state
    && typeof status.state === 'object'
    && String(status.state.capture_id || '').trim() !== '',
  );
}

/**
 * True ONLY when a fetched Moment bookmark has a confirmed, immutable snapshot
 * that is loadable on this machine. On a second machine after backup/restore
 * where the state file or emulator is absent, returns false so the UI degrades
 * cleanly to readable reminder + Play.
 */
export function isBookmarkSnapshotLoadable({ momentPayload = null, resumeStatus = null } = {}) {
  const payload = momentPayload || null;
  const item = payload?.item || payload;
  const link = item?.resume_state;
  if (!link || typeof link !== 'object' || link.immutable !== true || !link.file) {
    return false;
  }
  // RA hardcore makes every resume attempt a 409 RESUME_HARDCORE_RESTRICTED;
  // offering the button anyway is a dead end. Checked before the
  // `resume_state_available` shortcut so both paths honor it.
  if (resumeStatus && resumeStatus.hardcore_restricted === true) {
    return false;
  }
  if (typeof payload?.resume_state_available === 'boolean') {
    return payload.resume_state_available;
  }
  if (!resumeStatus || resumeStatus.enabled !== true || resumeStatus.capable !== true) {
    return false;
  }
  if (link.adapter_id && resumeStatus.adapter_id && link.adapter_id !== resumeStatus.adapter_id) {
    return false;
  }
  return Boolean(link.sha256);
}

/**
 * The Approved Moment's `screenshot_index` as a usable index, or `null` when the
 * bookmark has no screenshot.
 *
 * `Number(null)` is `0` and `Number('')` is `0`, so the old inline
 * `Number.isInteger(Number(item.screenshot_index)) && >= 0` guard in both shelves
 * treated a note-only bookmark as "screenshot 0" and swapped the game's cover for
 * an unrelated screenshot (or a 404). Absence has to be checked before coercion.
 */
export function momentScreenshotIndex(item) {
  const raw = item?.screenshot_index;
  if (raw === null || raw === undefined) return null;
  if (typeof raw === 'string' && raw.trim() === '') return null;
  const index = Number(raw);
  return Number.isInteger(index) && index >= 0 ? index : null;
}

/**
 * Parse a captured-at style timestamp as an absolute instant in ms.
 *
 * `Date.parse('YYYY-MM-DDTHH:MM:SS')` reads a suffix-less stamp as *local*
 * time, but the backends only ever stored UTC there (Rust wrote naive UTC
 * without a `Z`; older Python builds wrote naive local time).  Both now emit an
 * explicit `Z`/offset, so only stored values from an older build take this
 * path -- and reading them as UTC is the reading that matches the default
 * backend (PP-204).
 */
function parseShelfTimestamp(value) {
  const text = String(value ?? '').trim();
  if (!text) return NaN;
  const bare = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(text);
  return Date.parse(bare ? `${text.replace(' ', 'T')}Z` : text);
}

/**
 * Compare bookmark capture time against the latest rolling checkpoint capture
 * time. Returns true when both timestamps parse and the bookmark is strictly
 * older than the latest checkpoint.
 */
export function isBookmarkOlderThanLatest(bookmarkCapturedAt, latestCapturedAt) {
  if (!bookmarkCapturedAt || !latestCapturedAt) return false;
  const bMs = parseShelfTimestamp(bookmarkCapturedAt);
  const lMs = parseShelfTimestamp(latestCapturedAt);
  if (!Number.isFinite(bMs) || !Number.isFinite(lMs)) return false;
  return bMs < lMs;
}

/**
 * Format a compact short date/time label for shelf cards and checkpoint badges.
 */
export function formatShortShelfDate(value, locale = undefined) {
  if (!value) return '';
  const text = String(value).trim();
  const stamp = parseShelfTimestamp(text);
  const parsed = new Date(stamp);
  if (Number.isNaN(parsed.getTime())) {
    return text.replace('T', ' ').slice(0, 16);
  }
  try {
    return new Intl.DateTimeFormat(locale || undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    }).format(parsed);
  } catch {
    return text.replace('T', ' ').slice(0, 16);
  }
}

/**
 * Normalize one C2 recap outcome block (`checkpoint`, `vault`, or `zip_backup`).
 * Compatible with both 3.2 structured recap payloads and legacy 3.1 recaps.
 */
export function normalizeRecapOutcome(outcome, { legacyReady = false } = {}) {
  if (outcome && typeof outcome === 'object') {
    const rawStatus = String(outcome.status || 'unknown').toLowerCase();
    const status = VALID_OUTCOME_STATUSES.has(rawStatus) ? rawStatus : 'unknown';
    return {
      status,
      jobId: outcome.job_id ? String(outcome.job_id) : '',
      snapshotId: outcome.snapshot_id ? String(outcome.snapshot_id) : '',
      captureId: outcome.capture_id ? String(outcome.capture_id) : (outcome.snapshot_id ? String(outcome.snapshot_id) : ''),
      backup: outcome.backup ? String(outcome.backup) : '',
      reason: outcome.reason ? String(outcome.reason) : '',
      capturedAt: outcome.captured_at ? String(outcome.captured_at) : '',
      fromThisLaunch: outcome.from_this_launch === true,
    };
  }
  if (legacyReady) {
    return {
      status: 'saved',
      jobId: '',
      snapshotId: '',
      captureId: '',
      backup: '',
      reason: '',
      capturedAt: '',
      fromThisLaunch: false,
    };
  }
  return null;
}

/**
 * Check whether a session recap payload proves a checkpoint was captured from
 * THIS exact game and launch (required before offering "Keep this checkpoint").
 */
export function recapCheckpointForLaunch(payload, resumeStatus = null) {
  const launchId = String(payload?.launch_id || '').trim();
  if (!launchId) return null;
  const outcome = normalizeRecapOutcome(payload?.checkpoint);
  if (outcome && outcome.status === 'saved' && outcome.fromThisLaunch && outcome.captureId) {
    return {
      captureId: outcome.captureId,
      launchId,
      capturedAt: outcome.capturedAt,
    };
  }
  if (
    isResumeCheckpointReady(resumeStatus)
    && String(resumeStatus.state.launch_id || '').trim() === launchId
  ) {
    return {
      captureId: String(resumeStatus.state.capture_id).trim(),
      launchId,
      capturedAt: String(resumeStatus.state.captured_at || ''),
    };
  }
  return null;
}
