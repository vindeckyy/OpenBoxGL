// Setup Center Step 5 rendered `by_platform` with `.map`, which threw on the
// Rust backend's object shape and printed 0 for every total when a row had no
// `total` (FE-11). setup.js touches `location` at module scope, so it cannot be
// imported here: pull the shipped normalizer out and run it directly.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const SETUP = new URL('../../static/setup.js', import.meta.url);

function loadByPlatformRows() {
  const src = readFileSync(SETUP, 'utf8');
  const start = src.indexOf('function byPlatformRows(');
  assert.ok(start >= 0, 'static/setup.js must define a self-contained byPlatformRows()');
  let depth = 0;
  let end = -1;
  for (let index = src.indexOf('{', start); index < src.length; index += 1) {
    if (src[index] === '{') depth += 1;
    else if (src[index] === '}') {
      depth -= 1;
      if (depth === 0) {
        end = index;
        break;
      }
    }
  }
  assert.ok(end > 0, 'byPlatformRows() must have a balanced body');
  const body = src.slice(start, end + 1);
  return new Function(`${body}; return byPlatformRows;`)();
}

const byPlatformRows = loadByPlatformRows();

test('array rows from Python keep their platform and total', () => {
  const rows = byPlatformRows({
    by_platform: [
      { platform: 'NES', ready: 1, warning: 0, blocked: 1, total: 2 },
      { platform: 'SNES', ready: 0, warning: 1, blocked: 0, total: 1 },
    ],
  });
  assert.deepEqual(rows, [
    { platform: 'NES', ready: 1, total: 2 },
    { platform: 'SNES', ready: 0, total: 1 },
  ]);
});

test('object rows from the old Rust backend are normalized and the total is summed', () => {
  const rows = byPlatformRows({
    by_platform: { Other: { ready: 0, warning: 1, blocked: 2 } },
  });
  assert.deepEqual(rows, [{ platform: 'Other', ready: 0, total: 3 }]);
});

test('array rows without a total fall back to ready + warning + blocked', () => {
  const rows = byPlatformRows({
    by_platform: [{ platform: 'SNES', ready: 1, warning: 2, blocked: 3 }],
  });
  assert.deepEqual(rows, [{ platform: 'SNES', ready: 1, total: 6 }]);
});

test('a missing or unusable by_platform yields no rows instead of throwing', () => {
  assert.deepEqual(byPlatformRows({}), []);
  assert.deepEqual(byPlatformRows({ by_platform: null }), []);
  assert.deepEqual(byPlatformRows({ by_platform: 'nope' }), []);
  assert.deepEqual(byPlatformRows({ by_platform: [null, 4] }), []);
});

test('an object row without a platform field falls back to its key', () => {
  assert.deepEqual(byPlatformRows({ by_platform: { NES: { ready: 1 } } }), [
    { platform: 'NES', ready: 1, total: 1 },
  ]);
});
