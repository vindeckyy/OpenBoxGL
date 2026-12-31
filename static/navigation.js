/* Library navigation — 1.8.0
   Keyboard + gamepad navigation for the library grid and list view.
   Cards are real <button data-game> elements, so focus and Enter already
   work natively; this module moves focus between them (revealing off-window
   cards through library.js virtualization-aware focusGameIndex) and maps
   gamepad buttons through settings.controller_map, mirroring Big Box.
   Dialogs, open context menus, text fields, and Big Box suspend navigation.
*/
import { $, defaultControllerMap } from './util.js';
import { AppState, gameForSession } from './state.js';
import { visibleGameIds, focusGameIndex, gridMetrics, favorite, selectGame } from './library.js';
import { openContextMenu } from './dialogs.js';
import { captureMomentInteractive } from './moments.js';
import { registerGamepadSurface, syncGamepadLoop } from './gamepad.js';
import { firstEdge, keyAction, matchesKey } from './pure.js';

const HINT_DISMISS_AFTER_MS = 6000;
// One press is one action. Order decides when a user maps two actions to the
// same key; duplicate validation normally prevents that.
const ACTION_ORDER = ['play', 'favorite', 'random', 'pageLeft', 'pageRight', 'pause', 'menu', 'back'];
const KEY_ACTION_ORDER = ['play', 'favorite', 'random', 'page_left', 'page_right', 'pause', 'menu', 'back'];

// One source of truth for keyboard help.  The palette consumes this table for
// its ``?`` view, so shortcuts shown to users cannot drift from navigation.
export const SHORTCUTS = Object.freeze([
  { key: 'Ctrl/Cmd+K', labelKey: 'shortcuts.command_palette' },
  { key: 'Shift+M', labelKey: 'shortcuts.capture_moment' },
  { key: 'F', labelKey: 'shortcuts.favorite_focused' },
  { key: 'Esc', labelKey: 'shortcuts.close_selection' },
  { key: 'F1', labelKey: 'shortcuts.show_shortcuts' },
]);

function navigationBlocked() {
  if ($('bigBox') && !$('bigBox').hidden) return true;
  if (document.querySelector('dialog[open]')) return true;
  const menu = $('contextMenu');
  if (menu && !menu.hidden) return true;
  const el = document.activeElement;
  if (el && el !== document.body) {
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable) return true;
    if (!$('grid')?.contains(el)) return true;
  }
  if (!AppState.games.length) return true;
  return false;
}

function focusedGameId() {
  const el = document.activeElement?.closest?.('[data-game]');
  if (el) return Number(el.dataset.game);
  return AppState.selectedId;
}

function currentGameIndex() {
  const ids = visibleGameIds();
  if (!ids.length) return -1;
  const id = focusedGameId();
  if (id === null || id === undefined) return -1;
  return ids.indexOf(id);
}

function move(delta, { absolute = false } = {}) {
  const ids = visibleGameIds();
  if (!ids.length) return;
  const current = currentGameIndex();
  const target = absolute ? delta : (current < 0 ? 0 : current + delta);
  focusGameIndex(target);
}

function focusedContextMenu() {
  const id = focusedGameId();
  const card = id !== null && id !== undefined ? document.querySelector(`[data-game="${id}"]`) : null;
  if (!card) return;
  const rect = card.getBoundingClientRect();
  openContextMenu({ preventDefault: () => {}, clientX: rect.left + rect.width / 2, clientY: rect.top + rect.height / 2, target: card }, id);
}

function matchedKeyAction(event) {
  return KEY_ACTION_ORDER.find(action => matchesKey(event, keyAction(AppState.appSettings, action))) || null;
}

function handleKey(event) {
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  const target = event.target instanceof Element ? event.target : null;
  if (target?.closest('input,select,textarea,[contenteditable="true"]')) return;
  if (target?.closest('button:not([data-game]),[role="button"]:not([data-game])')) return;
  if (event.key === 'M' && event.shiftKey) {
    if ($('bigBox') && !$('bigBox').hidden) return;
    const active = document.activeElement;
    if (active?.tagName === 'INPUT' || active?.tagName === 'TEXTAREA' || active?.tagName === 'SELECT' || active?.isContentEditable || document.querySelector('dialog[open]')) return;
    const session = AppState.runningGames[0];
    // FE-106: this matched `session.game_id` against `item.id` first, but the
    // Python backend stores the row index in `game_id` (pkg/state/launch.py) and
    // the stable id in `stable_game_id`. After a re-sort or a re-import the two
    // disagree, and the Moment was attached to whichever game now holds that
    // row. gameForSession() reads the stable id first, for both backends.
    const game = gameForSession(session) || AppState.games.find(item => item.id === AppState.selectedId);
    if (!game) return;
    event.preventDefault();
    captureMomentInteractive(game, { trigger: 'hotkey', launchId: session?.launch_id }).catch(() => {});
    return;
  }
  if (navigationBlocked()) return;
  const { cols, page } = gridMetrics();
  const mapped = matchedKeyAction(event);
  if (mapped) {
    event.preventDefault();
    const id = focusedGameId();
    if (mapped === 'play') {
      const card = id !== null && id !== undefined ? document.querySelector(`[data-game="${id}"]`) : null;
      if (card) card.click();
      else move(0, { absolute: true });
    } else if (mapped === 'favorite') {
      if (id !== null && id !== undefined) favorite(id);
    } else if (mapped === 'random') {
      move(Math.floor(Math.random() * visibleGameIds().length), { absolute: true });
    } else if (mapped === 'page_left') {
      move(-Math.max(page, 1));
    } else if (mapped === 'page_right') {
      move(Math.max(page, 1));
    } else if (mapped === 'menu') {
      focusedContextMenu();
    } else if (mapped === 'back') {
      selectGame(null);
      document.activeElement?.blur?.();
    }
    // Pause has no library-level target; it is consumed so a remapped key
    // never falls through to directional navigation.
    return;
  }
  const actions = {
    ArrowRight: () => move(1),
    ArrowLeft: () => move(-1),
    ArrowDown: () => move(Math.max(cols, 1)),
    ArrowUp: () => move(-Math.max(cols, 1)),
    Home: () => move(0, { absolute: true }),
    End: () => move(visibleGameIds().length - 1, { absolute: true }),
  };
  const action = actions[event.key];
  if (action) {
    event.preventDefault();
    action();
  }
}

// ── Gamepad ────────────────────────────────────────────────────────────────
let gamepadPrev = {};

function gamepadActions(pad) {
  const mapping = { ...defaultControllerMap, ...(AppState.appSettings.controller_map || {}) };
  const pressed = action => Boolean(pad.buttons[mapping[action]]?.pressed);
  return {
    left: pad.buttons[14]?.pressed || pad.axes[0] < -0.6,
    right: pad.buttons[15]?.pressed || pad.axes[0] > 0.6,
    up: pad.buttons[12]?.pressed || pad.axes[1] < -0.6,
    down: pad.buttons[13]?.pressed || pad.axes[1] > 0.6,
    play: pressed('play'),
    back: pressed('back'),
    favorite: pressed('favorite'),
    random: pressed('random'),
    pageLeft: pressed('page_left'),
    pageRight: pressed('page_right'),
    pause: pressed('pause'),
    menu: pressed('menu'),
  };
}

// Surface handler for the unified loop (gamepad.js): handles one frame of
// input; the loop itself owns frame scheduling.
function pollNavigationGamepads() {
  const pads = navigator.getGamepads ? [...navigator.getGamepads()].filter(Boolean) : [];
  const pad = pads[0];
  if (!pad || navigationBlocked()) {
    gamepadPrev = {};
    return;
  }
  const current = gamepadActions(pad);
  const edge = action => current[action] && !gamepadPrev[action];
  const ids = visibleGameIds();
  const { cols, page } = gridMetrics();
  const edged = Object.fromEntries(Object.keys(current).map(action => [action, edge(action)]));
  const action = firstEdge(edged, ACTION_ORDER);
  if (!action) {
    if (edge('left')) move(-1);
    else if (edge('right')) move(1);
    else if (edge('up')) move(-Math.max(cols, 1));
    else if (edge('down')) move(Math.max(cols, 1));
  } else if (action === 'play') {
    // FE-106: A only re-focused the current card, so the button that means
    // "activate" did nothing once a card already had focus. Press it exactly as
    // the keyboard path does -- open the focused game's details -- and fall back
    // to selecting the first card when nothing is focused yet.
    const id = focusedGameId();
    const card = id !== null && id !== undefined ? document.querySelector(`[data-game="${id}"]`) : null;
    if (card) card.click();
    else if (ids.length) move(0, { absolute: true });
  } else if (action === 'back') {
    selectGame(null);
  } else if (action === 'favorite') {
    const id = focusedGameId();
    if (id !== null && id !== undefined) favorite(id);
  } else if (action === 'random') {
    if (ids.length) move(Math.floor(Math.random() * ids.length), { absolute: true });
  } else if (action === 'pageLeft') {
    move(-Math.max(page, 1));
  } else if (action === 'pageRight') {
    move(Math.max(page, 1));
  } else if (action === 'menu') {
    focusedContextMenu();
  }
  // Pause is a Big Box action; in the desktop library it is consumed so a
  // remapped button cannot also move the selection.
  gamepadPrev = current;
}

registerGamepadSurface({ priority: 40, isActive: () => !navigationBlocked(), tick: pollNavigationGamepads });

// ── Hint chip ──────────────────────────────────────────────────────────────
let hintTimer = 0;

function showGamepadHint() {
  const hint = $('gamepadHint');
  if (!hint) return;
  hint.textContent = AppState.appSettings.controller_prompt_hint || 'A Select · B Back · X Favorite · Y Menu · D-pad Navigate';
  hint.hidden = false;
  if (hintTimer) clearTimeout(hintTimer);
  hintTimer = setTimeout(hideGamepadHint, HINT_DISMISS_AFTER_MS);
}

function hideGamepadHint() {
  const hint = $('gamepadHint');
  if (hint) hint.hidden = true;
  if (hintTimer) clearTimeout(hintTimer);
  hintTimer = 0;
}

export function initNavigation() {
  document.addEventListener('keydown', handleKey);
  window.addEventListener('gamepadconnected', () => {
    showGamepadHint();
    syncGamepadLoop();
  });
  window.addEventListener('gamepaddisconnected', () => {
    hideGamepadHint();
    syncGamepadLoop();
  });
  document.addEventListener('visibilitychange', () => {
    syncGamepadLoop();
  });
  syncGamepadLoop();
}

export { showGamepadHint, hideGamepadHint };
