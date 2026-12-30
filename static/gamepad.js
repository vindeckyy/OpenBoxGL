/* Unified gamepad loop — exactly one rAF poll loop for the whole app.
 *
 * Surfaces register a {priority, isActive, tick, wantsLoop} handler; each
 * frame the loop dispatches to the highest-priority active surface:
 *   on-screen keyboard (5) → active modal dialog (8) → Big Box pause (10)
 *   → Big Box Continue shelf (12) → arcade room (20) → Big Box (30) → library (40).
 * wantsLoop keeps the loop alive for surfaces that need frames with no pad
 * connected (Big Box attract/screensaver timer); otherwise pad presence
 * drives it.
 *
 * Also owns held-button consumption (`consumeGamepadButtons`) so layer
 * transitions (closing OSK, closing a confirmation modal, closing Continue)
 * never fire a held Confirm/Back button twice on the underlying surface.
 */

import { defaultControllerMap } from './util.js';
import { AppState } from './state.js';

const surfaces = [];
let gamepadFrame = 0;
let consumeUntilRelease = false;
let lastConsumedState = {};
let modalPrevState = {};
let gamepadLoopStopped = false;

/** Register a surface's gamepad handling. Lower priority number wins. */
export function registerGamepadSurface({ priority, isActive, tick, wantsLoop = false }) {
  surfaces.push({ priority, isActive, tick, wantsLoop });
  surfaces.sort((a, b) => a.priority - b.priority);
}

/** Read the first connected standard gamepad, if any. */
export function firstConnectedGamepad() {
  try {
    const pads = navigator.getGamepads ? [...navigator.getGamepads()].filter(Boolean) : [];
    return pads[0] || null;
  } catch {
    return null;
  }
}

/** Read normalized digital/axis state for a gamepad using current controller_map. */
export function readGamepadState(pad) {
  if (!pad) return {};
  const mapping = { ...defaultControllerMap, ...(AppState.appSettings?.controller_map || {}) };
  const pressed = action => Boolean(pad.buttons?.[mapping[action]]?.pressed);
  return {
    left: Boolean(pad.buttons?.[14]?.pressed) || (pad.axes?.[0] ?? 0) < -0.6,
    right: Boolean(pad.buttons?.[15]?.pressed) || (pad.axes?.[0] ?? 0) > 0.6,
    up: Boolean(pad.buttons?.[12]?.pressed) || (pad.axes?.[1] ?? 0) < -0.6,
    down: Boolean(pad.buttons?.[13]?.pressed) || (pad.axes?.[1] ?? 0) > 0.6,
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

/**
 * Latch all currently held buttons so the next surface waits until they are
 * released before firing any edge action. Prevents Confirm/Back double-fires
 * across OSK, confirmation modals, Recap, and Continue shelf transitions.
 */
export function consumeGamepadButtons() {
  const pad = firstConnectedGamepad();
  const current = readGamepadState(pad);
  consumeUntilRelease = Object.values(current).some(Boolean);
  lastConsumedState = current;
  modalPrevState = current;
  if (AppState && typeof AppState === 'object') {
    AppState.gamepadState = { ...current };
    AppState.backPressedAt = 0;
  }
}

function anyGamepadConnected() {
  return Boolean(firstConnectedGamepad());
}

function safeActive(surface) {
  try {
    return Boolean(surface.isActive());
  } catch {
    return false;
  }
}

function loopWanted() {
  if (typeof document !== 'undefined' && document.hidden) return false;
  // A visible but unfocused window (another app/game is active) must not let
  // its controller drive OpenBox in the background.
  if (
    typeof document !== 'undefined'
    && typeof document.hasFocus === 'function'
    && !document.hasFocus()
  ) {
    return false;
  }
  if (anyGamepadConnected()) return true;
  return surfaces.some(surface => {
    const wants = typeof surface.wantsLoop === 'function' ? surface.wantsLoop() : Boolean(surface.wantsLoop);
    return wants && safeActive(surface);
  });
}

function topmostOpenDialog() {
  if (typeof document === 'undefined') return null;
  const open = [...document.querySelectorAll('dialog[open]')];
  return open.length ? open[open.length - 1] : null;
}

function dialogFocusableControls(dialog) {
  if (!dialog) return [];
  return [...dialog.querySelectorAll(
    'button:not([disabled]):not([hidden]), input:not([disabled]):not([hidden]), select:not([disabled]):not([hidden]), textarea:not([disabled]):not([hidden]), summary',
  )].filter(el => {
    if (el.closest('[hidden]')) return false;
    if (el.closest('#bigBoxOsk')) return false;
    return true;
  });
}

function pollActiveModalDialog() {
  if (document.hidden || !document.hasFocus()) {
    stopGamepadLoop();
    return;
  }
  const dialog = topmostOpenDialog();
  if (!dialog) return;
  const pad = firstConnectedGamepad();
  if (!pad) return;
  const current = readGamepadState(pad);
  const edge = action => Boolean(current[action]) && !modalPrevState[action];
  const controls = dialogFocusableControls(dialog);
  const active = document.activeElement;
  let index = controls.indexOf(active);

  if (edge('down') || edge('right')) {
    if (active?.tagName === 'SELECT' && edge('right') && active.options.length) {
      active.selectedIndex = (active.selectedIndex + 1) % active.options.length;
      active.dispatchEvent(new Event('change', { bubbles: true }));
    } else if (controls.length) {
      index = index < 0 ? 0 : (index + 1) % controls.length;
      controls[index].focus();
    }
  } else if (edge('up') || edge('left')) {
    if (active?.tagName === 'SELECT' && edge('left') && active.options.length) {
      active.selectedIndex = (active.selectedIndex - 1 + active.options.length) % active.options.length;
      active.dispatchEvent(new Event('change', { bubbles: true }));
    } else if (controls.length) {
      index = index < 0 ? controls.length - 1 : (index - 1 + controls.length) % controls.length;
      controls[index].focus();
    }
  } else if (edge('play')) {
    // FE-28: the `.primary` fallback could resolve to a control the dialog had
    // hidden (a step-2 confirm button, a section collapsed behind `[hidden]`),
    // and activating it walked into a branch the user could not see.
    const primary = [...dialog.querySelectorAll('.primary:not([disabled])')]
      .find(el => !el.hidden && !el.closest('[hidden]'));
    const target = index >= 0 ? controls[index] : (primary || controls[0]);
    if (target) {
      if (target.tagName === 'TEXTAREA' || (target.tagName === 'INPUT' && !['checkbox', 'radio', 'button', 'submit'].includes(target.type))) {
        target.focus();
        document.dispatchEvent(new CustomEvent('openbox:open-osk', { detail: { target } }));
      } else {
        target.click();
      }
      consumeGamepadButtons();
      return;
    }
  } else if (edge('back')) {
    consumeGamepadButtons();
    const cancelBtn = dialog.querySelector('[data-dialog-cancel], #a11yConfirmCancel, #a11yChoiceCancel, #a11yInputCancel, #recapDone, #closeRecap');
    if (cancelBtn instanceof HTMLElement && !cancelBtn.hidden && !cancelBtn.closest('[hidden]')) {
      cancelBtn.click();
    } else {
      // FE-28: a `cancel` listener that calls `preventDefault()` is saying "this
      // dialog must not close" -- the Game Editor's unsaved-changes prompt does
      // exactly that. `dispatchEvent` reports it (false); the old code threw that
      // answer away and closed the dialog, discarding the edits behind the prompt.
      const allowed = dialog.dispatchEvent(new Event('cancel', { cancelable: true }));
      if (allowed && dialog.open) dialog.close();
    }
    return;
  }

  if (Object.keys(current).some(edge)) {
    AppState.bigBoxLastInput = performance.now();
  }
  modalPrevState = current;
  AppState.gamepadState = { ...current };
}

registerGamepadSurface({
  priority: 8,
  isActive: () => Boolean(topmostOpenDialog()) && anyGamepadConnected(),
  tick: pollActiveModalDialog,
});

function tick() {
  gamepadFrame = 0;
  if (!loopWanted()) return;
  let dispatchAllowed = true;
  if (consumeUntilRelease) {
    const pad = firstConnectedGamepad();
    const current = readGamepadState(pad);
    const stillHeld = Object.keys(lastConsumedState).some(k => lastConsumedState[k] && current[k]);
    modalPrevState = current;
    if (AppState && typeof AppState === 'object') AppState.gamepadState = { ...current };
    if (stillHeld) {
      dispatchAllowed = false;
    } else {
      consumeUntilRelease = false;
      lastConsumedState = {};
    }
  }
  if (dispatchAllowed) {
    const surface = surfaces.find(safeActive);
    if (surface) {
      try {
        surface.tick();
      } catch {
        // One surface must not kill the loop for the others.
      }
    }
  }
  // A surface (or a blur/focus change) may have stopped the loop inside
  // `surface.tick()`; clearing `gamepadFrame` at entry made cancelAnimationFrame
  // a no-op, so honour the stop flag before re-arming.
  if (gamepadLoopStopped || !loopWanted()) {
    gamepadLoopStopped = false;
    return;
  }
  gamepadFrame = requestAnimationFrame(tick);
}

/** Start the loop if something needs it; safe to call from any lifecycle event. */
export function ensureGamepadLoop() {
  if (!gamepadFrame && loopWanted() && typeof requestAnimationFrame === 'function') {
    gamepadLoopStopped = false;
    gamepadFrame = requestAnimationFrame(tick);
  }
}

/** Stop the loop unconditionally. */
export function stopGamepadLoop() {
  gamepadLoopStopped = true;
  if (gamepadFrame) cancelAnimationFrame(gamepadFrame);
  gamepadFrame = 0;
}

/** Re-evaluate: run while a surface needs the loop, stop otherwise. */
export function syncGamepadLoop() {
  if (loopWanted()) ensureGamepadLoop();
  else stopGamepadLoop();
}

// S31: `tick()` bails without rescheduling, so any *event* that flips
// `loopWanted()` to false kills the loop permanently -- nothing in this module
// ever started it again. Alt-tab was the trigger: a windowed or unfocused
// browser reports `document.hasFocus() === false` while `document.hidden` stays
// false and `visibilitychange` does not fire, and a repo-wide search found no
// `focus`/`blur` listener anywhere in static/. Gamepad input then died until the
// user reopened Big Box. (osk.js guards the same way but re-syncs on open,
// which is why only this path stayed dead.)
//
// The fix has to cover both conditions that stop the loop, because they are
// genuinely different: visibility for a backgrounded *tab*, and focus for an
// unfocused *window* of a visible tab.
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => syncGamepadLoop());
  window.addEventListener('focus', () => syncGamepadLoop());
  window.addEventListener('blur', () => syncGamepadLoop());
  // A pad connected while no surface wanted the loop yet still needs a frame to
  // be noticed, and `gamepadconnected` is the only event that fires for it.
  window.addEventListener('gamepadconnected', () => syncGamepadLoop());
  window.addEventListener('gamepaddisconnected', () => syncGamepadLoop());
}
