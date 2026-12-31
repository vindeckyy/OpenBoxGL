/* Record That — the UI bridge used by recap, pause, and deeplink surfaces. */
import { api, AppState, notify } from './state.js';
import { t } from './i18n.js';

function gameId(value) {
  if (value && typeof value === 'object') return String(value.game_id || value.id || '');
  // FE-88: `String(value || '')` turned a row index of 0 (or a literal 0) into
  // "", which reads as "no game given". Only a real absence is empty.
  if (value === null || value === undefined) return '';
  return String(value);
}

// Mirrors handlers/clips.py's MAX_CLIPS_PER_GAME so the local copy keeps the same
// window the server does.
const MAX_CLIPS_PER_GAME = 100;

// FE-88: the capture route appends the clip to the game and returns it, but this
// module never told `AppState`, so `openClip(id)` immediately after a capture
// answered "not in your library" until the next full library refresh.
function rememberClip(id, clip) {
  if (!clip || !clip.clip_id) return;
  const game = AppState.games.find(item => gameId(item) === gameId(id));
  if (!game) return;
  if (!Array.isArray(game.clips)) game.clips = [];
  if (game.clips.some(item => String(item?.clip_id || '') === String(clip.clip_id))) return;
  game.clips.push(clip);
  if (game.clips.length > MAX_CLIPS_PER_GAME) game.clips.splice(0, game.clips.length - MAX_CLIPS_PER_GAME);
}

async function captureClip(options = {}) {
  const game = options.game || AppState.games.find(item => gameId(item) === gameId(options.gameId));
  const id = gameId(options.gameId ?? game);
  if (!id) throw new Error('A game is required to capture a clip.');
  const result = await api('/api/v2/clips/capture', {
    method: 'POST',
    body: JSON.stringify({ game_id: id, launch_id: options.launchId || '' }),
  });
  notify(result.fallback ? 'OBS replay unavailable — screenshot captured' : 'Replay clip saved');
  rememberClip(result.game_id || id, result.clip);
  document.dispatchEvent(new CustomEvent('clips:created', { detail: { ...result, game } }));
  return result;
}

async function createReel(gameOrId) {
  const game = gameOrId && typeof gameOrId === 'object'
    ? gameOrId
    : AppState.games.find(item => gameId(item) === gameId(gameOrId));
  const id = gameId(game);
  if (!id) throw new Error('A game is required to create a reel.');
  const result = await api('/api/v2/reels/create', { method: 'POST', body: JSON.stringify({ game_id: id }) });
  notify(t('notify.clips.reel_queued'));
  return result;
}

function openClip(clipId) {
  const id = String(clipId ?? '').trim();
  if (!id) {
    notify(t('notify.clips.id_required'));
    return false;
  }
  const game = AppState.games.find(item =>
    Array.isArray(item.clips) && item.clips.some(clip => String(clip?.clip_id || '') === id)
  );
  if (!game) {
    notify(t('notify.clips.not_in_library'));
    return false;
  }
  document.dispatchEvent(new CustomEvent('app:show-game', {
    detail: { gameId: game.game_id || game.id },
  }));
  setTimeout(() => document.getElementById('momentsTab')?.click(), 0);
  return true;
}

function registerClipHook() {
  const existing = window.OpenBoxClip || {};
  window.OpenBoxClip = { ...existing, capture: captureClip, createReel, openClip };
}

if (typeof window !== 'undefined') registerClipHook();

export { captureClip, createReel, openClip };
