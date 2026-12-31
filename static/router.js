/* Hash router — 1.8.0 (ADR 0021)
   Encodes the library view state in the URL hash so a refresh (or a shared
   link) restores the context: platform, category, playlist, filter preset,
   search query, selected game, and sort. replaceState-only: no history spam;
   the hash is written on every render and applied on boot/hashchange.
   The grid/list toggle stays a setting (not routed) on purpose.
*/
import { $ } from './util.js';
import { AppState, invalidateFilterCache } from './state.js';

const ROUTE_KEYS = ['platform', 'category', 'playlist', 'preset', 'q', 'x', 'game', 'sort'];

function encodeSegment(value) {
  return encodeURIComponent(String(value)).replace(/[!'()*]/g, char => `%${char.charCodeAt(0).toString(16).toUpperCase()}`);
}

function decodeSegment(value) {
  try { return decodeURIComponent(value); } catch { return value; }
}

function hashSegments() {
  return location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
}

/** Build the hash string for the current view state. */
function currentHash() {
  const parts = [];
  const push = (key, value) => {
    if (value !== undefined && value !== null && String(value) !== '') parts.push(`${key}/${encodeSegment(value)}`);
  };
  push('platform', AppState.platform && AppState.platform !== 'all' ? AppState.platform : '');
  push('category', AppState.platformCategory && AppState.platformCategory !== 'all' ? AppState.platformCategory : '');
  push('playlist', AppState.activePlaylist);
  push('preset', AppState.activeFilterPreset);
  push('q', $('sidebarSearch')?.value?.trim());
  const exclusions = AppState.filterExclusions || {};
  if (Object.keys(exclusions).length) push('x', JSON.stringify(exclusions));
  push('game', AppState.selectedId);
  push('sort', $('sort')?.value && $('sort').value !== 'title' ? $('sort').value : '');
  return `#/${parts.join('/')}`;
}

/** Write the current view state into the hash (no history entry). */
export function syncHash() {
  if (typeof history === 'undefined' || typeof location === 'undefined') return;
  const next = currentHash();
  // FE-98: in the default view `currentHash()` is `#/` while a page loaded
  // without a hash reports `''`, so the comparison never matched and every render
  // called replaceState again. Normalize the empty hash before comparing.
  if ((location.hash || '#/') === next) return;
  const base = `${location.pathname}${location.search}`;
  try {
    history.replaceState(null, '', next === '#/' ? base : base + next);
  } catch { /* a sandboxed or file:// document can refuse replaceState */ }
}

/** Apply the hash to AppState and the toolbar inputs. Returns true when something changed. */
export function applyHash() {
  const segments = hashSegments();
  // No hash at all means the page never described a view (a bare load, or a
  // `?deeplink=` that seeds the search box first): leave the state alone. An
  // explicit `#/` does describe one, and clears every filter.
  if (!segments.length && !location.hash) return false;
  let changed = false;
  // Values are encoded, but encodeURIComponent leaves [A-Za-z0-9] untouched,
  // so a search for "game" is the same segment as the game key. Only even
  // positions are keys; currentHash always writes key/value pairs.
  const values = new Map();
  for (let index = 0; index + 1 < segments.length; index += 2) {
    if (ROUTE_KEYS.includes(segments[index]) && !values.has(segments[index])) {
      values.set(segments[index], decodeSegment(segments[index + 1]));
    }
  }
  // FE-98: a key the hash omits is a *cleared* key. `pair()` only ever applied
  // keys that were present, so following a link — or pressing Back, or editing the
  // hash — to a shorter one left the previous platform/playlist/search filters in
  // force while the URL said otherwise.
  const pair = (key, apply, reset) => {
    if (values.has(key)) apply(values.get(key));
    else if (reset) reset();
  };
  pair('platform', value => { if (AppState.platform !== value) { changed = true; AppState.platform = value; } },
    () => { if (AppState.platform !== 'all') { changed = true; AppState.platform = 'all'; } });
  pair('category', value => { if ((AppState.platformCategory || 'all') !== value) { changed = true; AppState.platformCategory = value; } },
    () => { if ((AppState.platformCategory || 'all') !== 'all') { changed = true; AppState.platformCategory = 'all'; } });
  pair('playlist', value => { if (AppState.activePlaylist !== value) { changed = true; AppState.activePlaylist = value; } },
    () => { if (AppState.activePlaylist) { changed = true; AppState.activePlaylist = ''; } });
  pair('preset', value => { if (AppState.activeFilterPreset !== value) { changed = true; AppState.activeFilterPreset = value; } },
    () => { if (AppState.activeFilterPreset) { changed = true; AppState.activeFilterPreset = ''; } });
  pair('q', value => {
    const search = $('sidebarSearch');
    if (search && search.value.trim() !== value) { changed = true; search.value = value; invalidateFilterCache(); }
  }, () => {
    const search = $('sidebarSearch');
    if (search && search.value) { changed = true; search.value = ''; invalidateFilterCache(); }
  });
  pair('x', value => {
    let parsed;
    try { parsed = JSON.parse(value); } catch { return; }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
    const clean = {};
    Object.entries(parsed).slice(0, 20).forEach(([field, raw]) => {
      const values = (Array.isArray(raw) ? raw : [raw])
        .slice(0, 20)
        .filter(item => ['string', 'boolean', 'number'].includes(typeof item))
        .map(item => typeof item === 'string' ? item.slice(0, 80) : item);
      if (values.length) clean[field.slice(0, 40)] = values;
    });
    if (JSON.stringify(clean) !== JSON.stringify(AppState.filterExclusions || {})) {
      changed = true;
      AppState.filterExclusions = clean;
      invalidateFilterCache();
    }
  }, () => {
    if (Object.keys(AppState.filterExclusions || {}).length) {
      changed = true;
      AppState.filterExclusions = {};
      invalidateFilterCache();
    }
  });
  pair('game', value => {
    const id = Number(value);
    if (Number.isFinite(id) && AppState.selectedId !== id) { changed = true; AppState.selectedId = id; }
  }, () => {
    if (AppState.selectedId !== null) { changed = true; AppState.selectedId = null; }
  });
  pair('sort', value => {
    const sort = $('sort');
    if (sort && sort.value !== value && sort.querySelector(`option[value="${CSS.escape(value)}"]`)) {
      changed = true;
      sort.value = value;
    }
  }, () => {
    const sort = $('sort');
    // `currentHash()` omits `sort` when it is the default, so an absent key means
    // "back to title order".
    if (sort && sort.value !== 'title' && sort.querySelector('option[value="title"]')) {
      changed = true;
      sort.value = 'title';
    }
  });
  return changed;
}

export { ROUTE_KEYS };
