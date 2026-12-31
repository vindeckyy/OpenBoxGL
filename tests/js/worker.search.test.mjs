// Regressions for the search worker's shared helpers (FE-97).
//
// The worker runs off the main thread but must return the same rows the
// UI-thread fallback does: `filteredGames()` swaps between them depending on
// whether a worker answered, so a divergence shows up as "the search finds
// nothing, then finds it again".
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const worker = require('../../static/worker.search.js');

const library = [
  { id: 1, name: 'The Legend of Zelda', platform: 'NES' },
  { id: 2, name: 'Super Metroid', platform: 'SNES', alternate_names: 'Metroid 3' },
  { id: 3, name: 'Chrono Trigger', platform: 'SNES', alternate_names: ['Chrono Trigger', 'Kurono Toriga'] },
];

test('a query the index cannot answer still scans the library', () => {
  // `workerIndexedCandidates()` answers [] for a token it has no bucket for, and
  // [] is truthy: searchGames() used to trust it and return nothing, while the
  // UI-thread fallback scanned every game and matched on the fuzzy trigram path.
  const indexed = worker.workerIndexedCandidates('zelda', library);
  assert.ok(Array.isArray(indexed), 'the fast path answers');

  const results = worker.searchGames(library, 'zeld');
  assert.deepEqual(results.map(game => game.id), [1], 'a fuzzy match must survive an empty index answer');
});

test('a string alternate_names is searchable', () => {
  // `Array.isArray(x) ? x : []` spread dropped the string form from the haystack.
  assert.equal(worker.alternateNamesOf({ alternate_names: 'Metroid 3' }).length, 1);
  const results = worker.searchGames(library, 'metroid 3');
  assert.deepEqual(results.map(game => game.id), [2]);
});

test('an array alternate_names is searchable', () => {
  const results = worker.searchGames(library, 'kurono');
  assert.deepEqual(results.map(game => game.id), [3]);
});

test('the worker index is reused for the same library refresh', () => {
  // `games` arrives as a structured clone, so identity comparison never held and
  // every keystroke rebuilt the whole term index. The refresh counter is the key.
  const first = worker.buildWorkerIndex(library, 7);
  const clone = structuredClone(library);
  const second = worker.buildWorkerIndex(clone, 7);
  assert.equal(second, first, 'same refresh must reuse the cached index');

  const third = worker.buildWorkerIndex(clone, 8);
  assert.notEqual(third, first, 'a new refresh must rebuild the index');
});

test('the empty query returns the library in order', () => {
  assert.deepEqual(worker.searchGames(library, '   ').map(game => game.id), [1, 2, 3]);
});
