// Unit tests for the pure Continue shelf selector & bookmark/recap helpers in static/continue_shelf.js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_CONTINUE_ITEMS,
  MAX_CONTINUE_PINS,
  classifyShelfAvailability,
  isBookmarkOlderThanLatest,
  isBookmarkSnapshotLoadable,
  isResumeCheckpointReady,
  momentScreenshotIndex,
  normalizeRecapOutcome,
  recapCheckpointForLaunch,
  resolveDiscoveryContinueIds,
  selectContinueShelf,
  shouldShowDesktopContinueShelf,
} from '../../static/continue_shelf.js';

function mkGame(id, overrides = {}) {
  return {
    id: Number(id.replace(/\D/g, '') || 0),
    game_id: id,
    name: `Game ${id}`,
    platform: 'PC',
    platform_category: 'Computers',
    path_exists: true,
    store_installed: true,
    hidden: false,
    hide_in_bigbox: false,
    last_played: '',
    ...overrides,
  };
}

test('0 titles returns empty shelf and hides desktop strip', () => {
  const res = selectContinueShelf({
    games: [],
    continueShelf: { revision: 0, pins: [] },
    discovery: { continue_playing: [] },
  });
  assert.deepEqual(res.items, []);
  assert.equal(res.serverSupportsPins, true);
  assert.equal(shouldShowDesktopContinueShelf({ gamesCount: 0, itemsCount: 0 }), false);
  assert.equal(shouldShowDesktopContinueShelf({ gamesCount: 5, itemsCount: 0 }), false);
});

test('1 title returns single item in compact selection', () => {
  const games = [mkGame('g-1', { last_played: '2026-10-01T12:00:00' })];
  const discoveryIds = resolveDiscoveryContinueIds(games, { continue_playing: [0] });
  assert.deepEqual(discoveryIds, ['g-1']);
  const res = selectContinueShelf({
    games,
    continueShelf: { revision: 0, pins: [] },
    discoveryIds,
  });
  assert.equal(res.items.length, 1);
  assert.equal(res.items[0].gameId, 'g-1');
  assert.equal(res.items[0].pinned, false);
  assert.equal(res.items[0].action, 'play');
});

test('up to 6 distinct stable IDs: 3 pins in order + fill from discovery excluding duplicates', () => {
  const games = Array.from({ length: 10 }, (_, i) => mkGame(`g-${i + 1}`, {
    name: i < 2 ? 'Same Name' : `Game ${i + 1}`,
    last_played: `2026-10-0${(i % 9) + 1}T10:00:00`,
  }));
  const discovery = { continue_playing: [0, 1, 2, 3, 4, 5, 6, 7] };
  const discoveryIds = resolveDiscoveryContinueIds(games, discovery);
  const res = selectContinueShelf({
    games,
    continueShelf: {
      revision: 4,
      pins: [
        { game_id: 'g-8', moment_id: 'm-8' },
        { game_id: 'g-2' },
        { game_id: 'g-5' },
        { game_id: 'g-9' }, // over MAX_CONTINUE_PINS (3), ignored
      ],
    },
    discoveryIds,
  });
  assert.equal(MAX_CONTINUE_PINS, 3);
  assert.equal(MAX_CONTINUE_ITEMS, 6);
  assert.equal(res.revision, 4);
  assert.deepEqual(
    res.items.map(it => it.gameId),
    ['g-8', 'g-2', 'g-5', 'g-1', 'g-3', 'g-4'],
  );
  assert.equal(res.items[0].pinned, true);
  assert.equal(res.items[0].momentId, 'm-8');
  assert.equal(res.items[3].pinned, false);
  // Two games with the exact same name stay distinct by stable game_id!
  assert.equal(res.items[1].game.name, 'Same Name');
  assert.equal(res.items[3].game.name, 'Same Name');
  assert.notEqual(res.items[1].gameId, res.items[3].gameId);
});

test('hidden games never appear even through pins, and Big Box rules filter platform/category/game', () => {
  const games = [
    mkGame('g-hidden', { hidden: true }),
    mkGame('g-bb-hidden', { hide_in_bigbox: true }),
    mkGame('g-plat-hidden', { platform: 'Arcade' }),
    mkGame('g-cat-hidden', { platform: 'NES', platform_category: 'Consoles' }),
    mkGame('g-ok', { platform: 'PC', platform_category: 'Computers' }),
  ];
  const shelf = {
    revision: 2,
    pins: [
      { game_id: 'g-hidden' },
      { game_id: 'g-bb-hidden' },
      { game_id: 'g-ok' },
    ],
  };
  const desktop = selectContinueShelf({
    games,
    continueShelf: shelf,
    discoveryIds: ['g-hidden', 'g-bb-hidden', 'g-plat-hidden', 'g-cat-hidden', 'g-ok'],
    isBigBox: false,
  });
  assert.deepEqual(desktop.items.map(it => it.gameId), ['g-bb-hidden', 'g-ok', 'g-plat-hidden', 'g-cat-hidden']);

  const bigbox = selectContinueShelf({
    games,
    continueShelf: shelf,
    discoveryIds: ['g-hidden', 'g-bb-hidden', 'g-plat-hidden', 'g-cat-hidden', 'g-ok'],
    isBigBox: true,
    hiddenPlatforms: ['Arcade'],
    hiddenCategories: ['Consoles'],
  });
  assert.deepEqual(bigbox.items.map(it => it.gameId), ['g-ok']);
});

test('stale Moment ref keeps game pinned with momentMissing=true; dead game ref omitted', () => {
  const games = [mkGame('g-1')];
  const res = selectContinueShelf({
    games,
    continueShelf: {
      revision: 3,
      pins: [
        { game_id: 'g-deleted' },
        { game_id: 'g-1', moment_missing: true },
      ],
    },
    discoveryIds: [],
  });
  assert.equal(res.items.length, 1);
  assert.equal(res.items[0].gameId, 'g-1');
  assert.equal(res.items[0].momentMissing, true);
  assert.equal(res.items[0].momentId, '');
});

test('history off shows ONLY deliberate pins and sets hideRecency=true', () => {
  const games = [
    mkGame('g-1', { last_played: '2026-10-01T12:00:00' }),
    mkGame('g-2', { last_played: '2026-10-02T12:00:00' }),
  ];
  const res = selectContinueShelf({
    games,
    continueShelf: { revision: 1, pins: [{ game_id: 'g-1' }] },
    discoveryIds: ['g-2', 'g-1'],
    historyEnabled: false,
  });
  assert.equal(res.hideRecency, true);
  assert.deepEqual(res.items.map(it => it.gameId), ['g-1']);
});

test('restricted contexts (Museum / kiosk / attract) suppress all items', () => {
  const games = [mkGame('g-1', { last_played: '2026-10-01T12:00:00' })];
  const res = selectContinueShelf({
    games,
    continueShelf: { revision: 1, pins: [{ game_id: 'g-1', moment_id: 'm-1' }] },
    discoveryIds: ['g-1'],
    restricted: true,
  });
  assert.deepEqual(res.items, []);
  assert.equal(res.restricted, true);
});

test('unavailable auto-suggestions are hidden while intentional pins keep remedies', () => {
  const games = [
    mkGame('g-pin-missing', { path_exists: false, store_installed: false }),
    mkGame('g-pin-shelf', { manual_entry: true, path_exists: false }),
    mkGame('g-pin-install', { path_exists: false, store_installed: false, steam_installable: true }),
    mkGame('g-auto-missing', { path_exists: false, store_installed: false }),
    mkGame('g-auto-running', { path_exists: true }),
  ];
  const res = selectContinueShelf({
    games,
    continueShelf: {
      revision: 1,
      pins: [
        { game_id: 'g-pin-missing' },
        { game_id: 'g-pin-shelf' },
        { game_id: 'g-pin-install' },
      ],
    },
    discoveryIds: ['g-auto-missing', 'g-auto-running'],
    runningGames: [{ game_id: 'g-auto-running' }],
  });
  assert.deepEqual(
    res.items.map(it => [it.gameId, it.action]),
    [
      ['g-pin-missing', 'locate'],
      ['g-pin-shelf', 'setup_launch'],
      ['g-pin-install', 'install'],
      ['g-auto-running', 'running'],
    ],
  );
  // On Big Box, missing drive and shelf entry point back to desktop
  assert.equal(classifyShelfAvailability(games[0], { isBigBox: true }).action, 'desktop_only');
  assert.equal(classifyShelfAvailability(games[1], { isBigBox: true }).action, 'desktop_only');
});

test('running sessions match on stable_game_id as well as game_id (FE-115)', () => {
  // The Python backend stores the row index in `game_id` and the identity in
  // `stable_game_id` (pkg/state/launch.py); the Rust backend puts the stable id
  // in `game_id`. Both have to light the same card.
  const games = [
    mkGame('g-python-index', { last_played: '2026-10-02T12:00:00' }),
    mkGame('g-rust-stable', { last_played: '2026-10-01T12:00:00' }),
  ];
  const res = selectContinueShelf({
    games,
    continueShelf: { revision: 1, pins: [] },
    discoveryIds: ['g-python-index', 'g-rust-stable'],
    runningGames: [
      { game_id: 0, stable_game_id: 'g-python-index' },
      { game_id: 'g-rust-stable' },
    ],
  });
  const byId = new Map(res.items.map(item => [item.gameId, item]));
  assert.equal(byId.get('g-python-index').action, 'running');
  assert.equal(byId.get('g-rust-stable').action, 'running');
});

test('a numeric legacy game_id never matches a stable id (FE-115)', () => {
  // A pre-stable-id session carries only the row index. Treating "0" as an
  // identity marked whichever game happened to sort first as Running.
  const games = [mkGame('g-first', { last_played: '2026-10-01T12:00:00' })];
  const res = selectContinueShelf({
    games,
    continueShelf: { revision: 1, pins: [] },
    discoveryIds: ['g-first'],
    runningGames: [{ game_id: 0 }],
  });
  assert.equal(res.items[0].action, 'play');
});

test('older server without continue_shelf degrades to simple Play strip with serverSupportsPins=false', () => {
  const games = [mkGame('g-1', { last_played: '2026-10-01T12:00:00' })];
  const res = selectContinueShelf({
    games,
    continueShelf: undefined,
    discovery: null,
  });
  assert.equal(res.serverSupportsPins, false);
  assert.equal(res.items.length, 1);
  assert.equal(res.items[0].gameId, 'g-1');
  assert.equal(res.items[0].pinned, false);
});

test('desktop visibility gate suppresses strip for every filter/view/restricted context', () => {
  const base = { gamesCount: 10, itemsCount: 2 };
  assert.equal(shouldShowDesktopContinueShelf(base), true);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, dismissed: true }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, restricted: true }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, view: 'favorites' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, view: 'hidden' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, platform: 'SNES' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, platformCategory: 'Consoles' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, activePlaylist: 'Weekend' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, activeFilterPreset: 'Short' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, bulkMode: true }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, searchQuery: 'mario' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, esrbFilter: 'T' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, sourceFilter: 'Steam' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, explorerRules: { genre: 'RPG' } }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, smartFilterRules: { has_saves: true } }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, filterExclusions: { platform: ['PC'] } }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, importBatchId: 'batch-1' }), false);
  assert.equal(shouldShowDesktopContinueShelf({ ...base, isTrash: true }), false);
});

test('bookmark age warning, checkpoint readiness, second-machine degradation, and recap outcome parsing', () => {
  assert.equal(
    isBookmarkOlderThanLatest('2026-10-01T10:00:00Z', '2026-10-01T11:00:00Z'),
    true,
  );
  assert.equal(
    isBookmarkOlderThanLatest('2026-10-01T12:00:00Z', '2026-10-01T11:00:00Z'),
    false,
  );
  assert.equal(
    isResumeCheckpointReady({ enabled: true, capable: true, available: true, stale: false, state: { capture_id: 'cap-1' } }),
    true,
  );
  assert.equal(
    isResumeCheckpointReady({ enabled: true, capable: true, available: true, stale: true, state: { capture_id: 'cap-1' } }),
    false,
  );
  assert.equal(
    isBookmarkSnapshotLoadable({
      momentPayload: {
        item: { resume_state: { immutable: true, file: 'moments/m1.state', sha256: 'abc' } },
        resume_state_available: false,
      },
    }),
    false,
  );
  assert.equal(
    isBookmarkSnapshotLoadable({
      momentPayload: {
        item: { resume_state: { immutable: true, file: 'moments/m1.state', sha256: 'abc' } },
        resume_state_available: true,
      },
    }),
    true,
  );
  const vault = normalizeRecapOutcome({ status: 'saved', snapshot_id: 'snap-1', from_this_launch: true });
  assert.equal(vault.status, 'saved');
  assert.equal(vault.snapshotId, 'snap-1');
  assert.equal(
    recapCheckpointForLaunch({
      launch_id: 'launch-9',
      checkpoint: { status: 'saved', capture_id: 'cap-9', from_this_launch: true, captured_at: '2026-10-01T12:00:00Z' },
    })?.captureId,
    'cap-9',
  );
  // Stale checkpoint from an earlier launch must not qualify for "Keep this checkpoint"
  assert.equal(
    recapCheckpointForLaunch({
      launch_id: 'launch-9',
      checkpoint: { status: 'saved', capture_id: 'cap-8', from_this_launch: false },
    }),
    null,
  );
});

// FE-62 / FE-74: a note-only bookmark stores `screenshot_index: null`, and
// `Number(null)` is 0 -- both Continue shelves used to swap the cover for an
// unrelated screenshot[0] (or a 404) because they only checked Number.isInteger.
test('momentScreenshotIndex treats a missing screenshot index as absent', () => {
  assert.equal(momentScreenshotIndex({ screenshot_index: null }), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: undefined }), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: '' }), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: '   ' }), null);
  assert.equal(momentScreenshotIndex({}), null);
  assert.equal(momentScreenshotIndex(null), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: 'none' }), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: -1 }), null);
  assert.equal(momentScreenshotIndex({ screenshot_index: 1.5 }), null);
});

test('momentScreenshotIndex keeps a real screenshot index', () => {
  assert.equal(momentScreenshotIndex({ screenshot_index: 0 }), 0);
  assert.equal(momentScreenshotIndex({ screenshot_index: 3 }), 3);
  assert.equal(momentScreenshotIndex({ screenshot_index: '2' }), 2);
});
