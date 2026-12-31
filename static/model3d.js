/* CSS-only 3D cover models. No WebGL, no external assets: the front cover is
   the game's existing box art and the spine/back fall back to it. */
import { $, escapeHtml } from './util.js';
import { clampAngle } from './pure.js';
import {
  consumeGamepadButtons,
  ensureGamepadLoop,
  readGamepadState,
  registerGamepadSurface,
  syncGamepadLoop,
} from './gamepad.js';

export { clampAngle };
import { AppState, media, coverSource } from './state.js';

export const COVER_MODELS = ['box', 'jewel', 'long_jewel', 'double_jewel', 'cassette', 'none'];

export function coverModelFor(game) {
  const settings = AppState.appSettings || {};
  const platform = game?.platform || '';
  const choices = [game?.cover_model, settings.cover_model_by_platform?.[platform], settings.cover_model];
  return choices.find(value => COVER_MODELS.includes(value)) || 'box';
}

export function modelStyleFor(game) {
  const settings = AppState.appSettings || {};
  const platform = game?.platform || '';
  return {
    model: coverModelFor(game),
    back: settings.model_back_by_platform?.[platform] || 'angled',
    caseStyle: settings.model_case_by_platform?.[platform] || 'clear',
    rotationLock: settings.model_rotation_lock_by_platform?.[platform] || settings.model_rotation_lock || 'free',
  };
}

function imageTag(game, kind, className) {
  const has = kind === 'cover' ? game.has_cover : kind === 'box_back' ? game.has_box_back : game.has_box_spine;
  if (!has) return `<span class="${className} model-fallback">${escapeHtml(game.name || '')}</span>`;
  return `<img class="${className}" src="${kind === 'cover' ? coverSource(game) : media(game, kind)}" alt="" loading="lazy" decoding="async">`;
}

export function renderCoverModel(game, options = {}) {
  const style = modelStyleFor(game);
  const chosen = options.model || style.model;
  const rotationLock = options.rotationLock || style.rotationLock;
  const angle = options.angle || 0;
  const angleX = options.angleX || 0;
  const fullscreen = Boolean(options.fullscreen);
  const tools = options.tools !== false;
  if (chosen === 'none') return `<div class="model-flat">${imageTag(game, 'cover', 'model-flat-image')}</div>`;
  const rotated = clampAngle(angle, rotationLock, 'y');
  const tilted = clampAngle(angleX, rotationLock, 'x');
  const backStyle = (options.back || style.back) === 'straight' ? 'straight' : 'angled';
  const caseKind = (options.caseStyle || style.caseStyle) === 'solid' ? 'solid' : 'clear';
  const modelTools = tools
    ? '<div class="model-tools"><button type="button" data-model-rotate="15" aria-label="Rotate right">↻</button><button type="button" data-model-flip aria-label="Flip model">⇄</button><button type="button" data-model-fullscreen aria-label="Full screen model">⛶</button></div>'
    : '';
  return `<div class="model-3d" data-model="${escapeHtml(chosen)}" data-rotation-lock="${escapeHtml(rotationLock)}" data-back="${backStyle}" data-case="${caseKind}" style="--model-angle:${rotated}deg;--model-angle-x:${tilted}deg"${fullscreen ? ' data-model-fullscreen="1"' : ''}>
    <div class="model-rotator">
      <div class="model-face model-back">${imageTag(game, 'box_back', 'model-cover-image')}</div>
      <div class="model-face model-spine model-spine-first">${imageTag(game, 'box_spine', 'model-spine-image')}</div>
      <div class="model-face model-front">${imageTag(game, 'cover', 'model-cover-image')}<span class="model-jcard">${escapeHtml(game.name || '')}</span></div>
      ${chosen === 'double_jewel' ? `<div class="model-face model-spine model-spine-alt">${imageTag(game, 'box_spine', 'model-spine-image')}</div>` : ''}
    </div>
    ${modelTools}
  </div>`;
}

export function bindCoverModel(root, { rotationLock = '' } = {}) {
  if (!root) return;
  const model = root.querySelector('.model-3d');
  if (!model) return;
  rotationLock = rotationLock || model.dataset.rotationLock || 'free';
  let drag = null;
  let dragged = false;
  const readAngle = () => Number.parseFloat(model.style.getPropertyValue('--model-angle')) || 0;
  const readTilt = () => Number.parseFloat(model.style.getPropertyValue('--model-angle-x')) || 0;
  // FE-86: the drag handler clamped to the platform's rotation lock, but the
  // Rotate/Flip buttons and the arrow keys wrote the raw angle — so a "no spin"
  // or "no tilt" model still turned. Every write goes through the lock here.
  const apply = (angle = readAngle(), angleX = readTilt()) => {
    model.style.setProperty('--model-angle', `${clampAngle(angle, rotationLock, 'y')}deg`);
    model.style.setProperty('--model-angle-x', `${clampAngle(angleX, rotationLock, 'x')}deg`);
  };
  root.querySelectorAll('[data-model-rotate]').forEach(button => {
    button.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      apply(readAngle() + (Number(button.dataset.modelRotate) || 15), readTilt());
    };
  });
  root.querySelectorAll('[data-model-flip]').forEach(button => {
    button.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      apply(readAngle() + 180, readTilt());
    };
  });
  root.querySelectorAll('[data-model-fullscreen]').forEach(button => {
    button.onclick = event => {
      event.preventDefault();
      event.stopPropagation();
      if (document.fullscreenElement === model) document.exitFullscreen?.();
      else { ensureGamepadLoop(); model.requestFullscreen?.().catch(() => {}); }
    };
  });
  model.addEventListener('pointerdown', event => {
    // FE-128: a right-click (or middle-click) started a rotation drag, and it
    // armed pointer capture without the try/catch every other capture site has --
    // `setPointerCapture` throws NotFoundError for a pointer that is already
    // gone, which took the whole handler with it.
    if (event.button !== 0) return;
    if (event.target.closest('button')) return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY, startAngle: readAngle(), startAngleX: readTilt() };
    dragged = false;
    try { model.setPointerCapture?.(event.pointerId); } catch { /* pointer already gone */ }
  });
  model.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.id) return;
    if (Math.abs(event.clientX - drag.x) + Math.abs(event.clientY - drag.y) > 4) dragged = true;
    const angle = rotationLock !== 'vertical'
      ? clampAngle(drag.startAngle + (event.clientX - drag.x) * 0.4, 'free', 'y')
      : readAngle();
    const angleX = rotationLock !== 'horizontal'
      ? clampAngle(drag.startAngleX - (event.clientY - drag.y) * 0.4, 'free', 'x')
      : readTilt();
    apply(angle, angleX);
  });
  // FE-86: a rotation drag ends with a `click` on the model. Big Box's CoverFlow
  // card listens for that click and re-rendered the stage, resetting the cover
  // to 0°. A drag is not a tap, so swallow just that click.
  model.addEventListener('click', event => {
    if (!dragged) return;
    dragged = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  const release = () => {
    if (!drag) return;
    const pointerId = drag.id;
    drag = null;
    try { model.releasePointerCapture?.(pointerId); } catch { /* capture already released */ }
  };
  model.addEventListener('pointerup', release);
  model.addEventListener('pointercancel', release);
  model.addEventListener('keydown', event => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    // FE-86: `#bigBox` binds the same arrows to moveBigBox(), and the model sits
    // inside it — one press rotated the cover *and* switched games. The press is
    // ours while the model has focus.
    event.preventDefault();
    event.stopPropagation();
    apply(readAngle() + (event.key === 'ArrowRight' ? 15 : -15), readTilt());
  });
  model.tabIndex = 0;
}

export function mountCoverModel(selector, game, options = {}) {
  const host = typeof selector === 'string' ? $(selector) : selector;
  if (!host) return;
  host.innerHTML = renderCoverModel(game, options);
  bindCoverModel(host, options);
}

// Fullscreen 3D models keep the gamepad usable without stealing Big Box or
// library navigation: the surface is active only while the browser reports the
// model itself as the fullscreen element. Left/right rotate in the same 15°
// steps as the arrow keys; the bounded loop wakes on fullscreenentry and on
// `gamepadconnected`, which is all this surface ever needs.
let fullscreenPadPrev = {};
function fullscreenModelElement() {
  const element = typeof document !== 'undefined' ? document.fullscreenElement : null;
  return element?.classList?.contains('model-3d') ? element : null;
}
function rotateFullscreenModel(delta) {
  const model = fullscreenModelElement();
  if (!model) return;
  // FE-86: the gamepad path wrote the raw angle, ignoring the model's own lock.
  const lock = model.dataset.rotationLock || 'free';
  const angle = Number.parseFloat(model.style.getPropertyValue('--model-angle')) || 0;
  model.style.setProperty('--model-angle', `${clampAngle(angle + delta, lock, 'y')}deg`);
}
function pollFullscreenModelGamepad() {
  const model = fullscreenModelElement();
  const pad = model && navigator.getGamepads ? [...navigator.getGamepads()].find(Boolean) : null;
  if (!model || !pad) { fullscreenPadPrev = {}; return; }
  const state = readGamepadState(pad);
  if (state.back && !fullscreenPadPrev.back) {
    // Back exits fullscreen (and must not also fire on the surface below).
    consumeGamepadButtons();
    document.exitFullscreen?.();
    fullscreenPadPrev = {};
    return;
  }
  if (state.left && !fullscreenPadPrev.left) rotateFullscreenModel(-15);
  else if (state.right && !fullscreenPadPrev.right) rotateFullscreenModel(15);
  fullscreenPadPrev = { left: state.left, right: state.right, back: state.back };
}
registerGamepadSurface({
  priority: 5,
  isActive: () => Boolean(fullscreenModelElement()),
  tick: pollFullscreenModelGamepad,
  // FE-128: `wantsLoop: true` kept the shared rAF polling at 60 fps for as long
  // as a model was fullscreen, and `pollFullscreenModelGamepad` returns on its
  // first line when no pad is connected -- so the loop burned a frame callback
  // forever for a surface that could not do anything with it. Pad presence
  // already drives the loop (`loopWanted()`), `gamepadconnected` and
  // `fullscreenchange` both call `syncGamepadLoop()`, so nothing is lost.
  wantsLoop: false,
});
if (typeof document !== 'undefined') {
  document.addEventListener('fullscreenchange', () => {
    fullscreenPadPrev = {};
    syncGamepadLoop();
  });
}
