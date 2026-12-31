/**
 * worker.search.js — trigram expansion off main thread with fallback.
 * Shared trigram logic with main thread (state.js / util.js) to ensure identical results.
 * Protocol: postMessage {id, type:'search', query, games} -> postMessage {id, results, degraded}
 * Fallback: when Worker absent, library.js uses main-thread filteredGames()/index path directly.
 */

// Shared trigram helpers (mirrors static/util.js + static/state.js indexTerms)
const SEARCH_INDEX_MAX_TERM = 32;

// FE-97: `alternate_names` arrives either as an array or as one string.
// `Array.isArray(x) ? x : []` dropped the string form from every haystack, so a
// game with `alternate_names: "Zelda no Densetsu"` never matched that name.
function alternateNamesOf(game) {
  const raw = game && game.alternate_names;
  if (Array.isArray(raw)) return raw.filter(v => v !== undefined && v !== null && v !== '');
  return raw === undefined || raw === null || raw === '' ? [] : [raw];
}

function indexValues(game) {
  return [game.name, game.sort_title, ...alternateNamesOf(game)]
    .filter(v => v !== undefined && v !== null && v !== '')
    .map(v => String(v).toLowerCase());
}

function indexTerms(values) {
  const terms = new Set();
  values.forEach(value => {
    (value.match(/[a-z0-9]+/g) || []).forEach(word => {
      const limited = word.slice(0, SEARCH_INDEX_MAX_TERM);
      const longest = Math.min(limited.length, 9);
      for (let len = 2; len <= longest; len++) {
        for (let i = 0; i <= limited.length - len; i++) terms.add(limited.slice(i, i + len));
      }
    });
    const words = value.match(/[a-z0-9]+/g) || [];
    if (words.length > 1) terms.add(words.map(w => w[0]).join(''));
    if (words.length > 2 && ['the', 'a', 'an'].includes(words[0])) terms.add(words.slice(1).map(w => w[0]).join(''));
  });
  return terms;
}

// Trigram expansion: for a query string, produce trigram set for fuzzy matching
function trigramsOf(value) {
  const s = String(value || '').toLowerCase();
  const out = new Set();
  // 3-gram sliding window
  for (let i = 0; i <= s.length - 3; i++) out.add(s.slice(i, i + 3));
  // also add bigrams for short queries (keeps parity with indexTerms bigram path)
  for (let i = 0; i <= s.length - 2; i++) out.add(s.slice(i, i + 2));
  return out;
}

function expandTrigrams(query) {
  const terms = new Set();
  const words = String(query || '').toLowerCase().match(/[a-z0-9]+/g) || [];
  words.forEach(word => {
    for (const tri of trigramsOf(word)) terms.add(tri);
    // keep original word prefix/suffix for indexedTitleCandidates parity
    const limited = word.slice(0, SEARCH_INDEX_MAX_TERM);
    for (let end = 2; end <= Math.min(limited.length, 9); end++) terms.add(limited.slice(0, end));
    for (let len = 2; len <= Math.min(limited.length, 9); len++) terms.add(limited.slice(limited.length - len));
  });
  // acronym expansion (e.g., "oot" -> "ocarina of time")
  if (words.length === 1 && words[0].length >= 2 && words[0].length <= 8) {
    terms.add(words[0]);
  }
  return [...terms];
}

// Build an in-worker search index (mirrors state.js buildSearchIndex)
let _workerIndex = { games: null, refresh: null, title: new Map(), all: [] };

function buildWorkerIndex(games, refresh = null) {
  // FE-97: `games` is a structured clone on every message, so
  // `_workerIndex.games === games` was never true and the whole term index was
  // rebuilt on every keystroke. The library's refresh counter travels with the
  // payload and is the cache key; without one, fall back to identity.
  if (refresh !== null && _workerIndex.refresh === refresh) return _workerIndex;
  if (refresh === null && _workerIndex.games === games) return _workerIndex;
  const title = new Map();
  games.forEach(game => {
    for (const term of indexTerms(indexValues(game))) {
      let bucket = title.get(term);
      if (!bucket) title.set(term, bucket = []);
      bucket.push(game);
    }
  });
  _workerIndex = { games, refresh, title, all: games };
  return _workerIndex;
}

function workerIndexedCandidates(query, games, refresh = null) {
  if (!query || /[:"]/.test(query)) return null;
  // minimal token parse: split on space, check for key:value
  const tokens = String(query).trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!tokens.length || tokens.some(t => t.includes(':') || t.startsWith('-') || !/^[a-z0-9]+$/.test(t) || t.length < 2 || t.length > 9)) return null;
  const idx = buildWorkerIndex(games, refresh);
  let ids = null;
  for (const tok of tokens) {
    const key = tok.slice(0, SEARCH_INDEX_MAX_TERM);
    if (!idx.title.has(key)) return null;
    const bucket = idx.title.get(key) || [];
    const next = new Set(bucket.map(g => g.id));
    ids = ids === null ? next : new Set([...ids].filter(id => next.has(id)));
    if (!ids.size) break;
  }
  return ids && ids.size ? idx.all.filter(g => ids.has(g.id)) : [];
}

// Main search entry used by both worker and fallback (ensures identical results)
function searchGames(games, query, refresh = null) {
  if (!query || !String(query).trim()) return games.slice();
  // Try indexed fast path first
  const candidates = workerIndexedCandidates(query, games, refresh);
  // FE-97: `[]` is truthy, so a token the index did not hold produced an empty
  // candidate list and the search returned nothing — while the UI-thread fallback
  // scanned every game and found the trigram match. An empty answer from the index
  // is no answer: scan instead.
  const source = candidates && candidates.length ? candidates : games;
  // Fallback to full scan using trigram + substring (mirrors advancedQueryMatches)
  const q = String(query).trim().toLowerCase();
  const qTrigrams = trigramsOf(q);
  return source.filter(game => {
    const hay = [game.name, game.sort_title, ...alternateNamesOf(game)].filter(Boolean).join(' ').toLowerCase();
    if (hay.includes(q)) return true;
    // trigram fuzzy: at least half trigrams match
    if (qTrigrams.size >= 3) {
      const hayTrigrams = trigramsOf(hay);
      let common = 0;
      for (const t of qTrigrams) if (hayTrigrams.has(t)) common++;
      if (common / qTrigrams.size >= 0.5) return true;
    }
    // acronym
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

// Facet counts for the library filter chips. Mirrors
// static/pure.js::facetCountsFromPlatforms: the worker and the UI thread
// must produce the same numbers, because the chips show one or the other
// depending on whether the worker answered.
function facetCountsFromPlatforms(platforms, platformCategories) {
  const platform = {};
  const platformCategory = {};
  const categories = platformCategories || {};
  for (const value of Array.isArray(platforms) ? platforms : []) {
    const name = value || 'Unspecified';
    platform[name] = (platform[name] || 0) + 1;
    const category = categories[value] || 'Other';
    platformCategory[category] = (platformCategory[category] || 0) + 1;
  }
  return { platform: platform, platform_category: platformCategory };
}

function facetCounts(games, platformCategories) {
  const platforms = [];
  for (const game of Array.isArray(games) ? games : []) {
    if (!game || typeof game !== 'object') continue;
    platforms.push(game.platform);
  }
  return facetCountsFromPlatforms(platforms, platformCategories);
}

// The last library payload the main thread sent. Facet requests are small and
// arrive often (every render), so the platforms travel only when they change.
let cachedPlatforms = [];
let cachedCategories = {};

// Worker message protocol
function handleWorkerMessage(e) {
  const data = e.data || {};
  const id = data.id;
  try {
    if (data.type === 'expand') {
      const out = expandTrigrams(data.query || '');
      self.postMessage({ id, type: 'expand', trigrams: out });
    } else if (data.type === 'search') {
      const games = Array.isArray(data.games) ? data.games : [];
      const query = String(data.query || '');
      const refresh = Number.isFinite(Number(data.refresh)) ? Number(data.refresh) : null;
      const results = searchGames(games, query, refresh);
      self.postMessage({ id, type: 'search', results, count: results.length });
    } else if (data.type === 'warm') {
      const games = Array.isArray(data.games) ? data.games : [];
      buildWorkerIndex(games, Number.isFinite(Number(data.refresh)) ? Number(data.refresh) : null);
      self.postMessage({ id, type: 'warm', ok: true });
    } else if (data.type === 'facets') {
      // The main thread sends the platform values only when they changed;
      // the counts are always computed from the freshest payload it has seen.
      if (Array.isArray(data.platforms)) cachedPlatforms = data.platforms;
      if (data.platform_categories && typeof data.platform_categories === 'object') {
        cachedCategories = data.platform_categories;
      }
      const counts = facetCountsFromPlatforms(cachedPlatforms, cachedCategories);
      self.postMessage({ id: id, type: 'facets', generation: data.generation, counts: counts });
    } else {
      self.postMessage({ id, error: 'unknown type' });
    }
  } catch (err) {
    // FE-97: keep the type and generation so the UI thread can retire the right
    // request (and clear its busy state) instead of ignoring the error.
    self.postMessage({ id, type: data.type, generation: data.generation, error: String(err && err.message || err) });
  }
}

// The worker scope only exists in a browser worker. The guard keeps the file
// importable from node --test, which exercises the shared helpers directly.
if (typeof self !== 'undefined') {
  self.onmessage = handleWorkerMessage;
}

// Export for main-thread fallback testing (when imported as module)
if (typeof module !== 'undefined' && module.exports) {
  module.exports = { trigramsOf, expandTrigrams, searchGames, buildWorkerIndex, workerIndexedCandidates, indexTerms, indexValues, alternateNamesOf, facetCounts, facetCountsFromPlatforms };
}
