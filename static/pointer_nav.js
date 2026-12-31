/* Pointer, wheel, trackball, and spinner navigation for Big Box.
   The surface owns no game state: steps and page turns are callbacks. */

function clampSensitivity(value) {
  const number = Number(value);
  return Number.isFinite(number) ? Math.min(20, Math.max(1, number)) : 6;
}

function ignoredTarget(target) {
  return Boolean(target?.closest?.('input,select,textarea,button,a'));
}

// Travel before a press becomes a drag. The threshold is a gate, not distance:
// it is subtracted from the gesture when the drag starts.
const DRAG_DEADZONE = 10;
const MAX_DRAG_STEPS_PER_MOVE = 1;

export function createPointerNavigator({
  surface,
  sensitivity = 6,
  onStep = () => {},
  onPage = () => {},
  onActivate = () => {},
  onActivity = () => {},
  // FE-22: the caller knows where its overlays are. Without this hook a click on
  // a Continue/Pause/Party panel (or the screensaver) counted as "pointer
  // activity" and re-activated the carousel game underneath it.
  isIgnored = () => false,
  wheelEnabled = true,
  dragEnabled = true,
}) {
  if (!surface) return { destroy() {} };
  const scale = clampSensitivity(sensitivity);
  const wheelStepSize = 40 / scale;
  // Drag distance uses the same sensitivity scale as the wheel: higher
  // sensitivity means a shorter gesture per step.
  //
  // FE-124: two things turned a flick into a teleport. `12 / scale` is 2 px at
  // the default sensitivity 6 -- less than a quarter of the 10 px deadzone -- so
  // simply crossing the deadzone emitted five steps. And the origin stayed at
  // `pointerdown`, so the deadzone travel itself was converted into steps: one
  // 36 px jump past the threshold ran 18 `onStep` calls before the carousel
  // could repaint. A step is now never smaller than half the deadzone, and one
  // `pointermove` advances the stage by at most one slot.
  const dragStepSize = Math.max(DRAG_DEADZONE / 2, 12 / scale);
  let wheelAccumulator = 0;
  let wheelDirection = 0;
  let drag = null;
  let suppressClick = false;

  const observe = () => {
    try { onActivity(); } catch { /* activity is advisory */ }
  };

  // One predicate for "this press belongs to something else": a control, an
  // overlay the caller excludes, or `.model-3d` (whose drag rotates the model).
  const skip = target => ignoredTarget(target) || Boolean(isIgnored(target));

  const onWheel = event => {
    if (!wheelEnabled || skip(event.target)) return;
    observe();
    const modeScale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 400 : 1;
    const deltaX = Number(event.deltaX || 0) * modeScale;
    const deltaY = Number(event.deltaY || 0) * modeScale;
    const delta = Math.abs(deltaX) > Math.abs(deltaY) ? deltaX : deltaY;
    if (!delta) return;
    if (event.shiftKey) {
      event.preventDefault();
      wheelAccumulator = 0;
      wheelDirection = 0;
      onPage(Math.sign(delta));
      return;
    }
    const direction = Math.sign(delta);
    if (direction !== wheelDirection) {
      wheelAccumulator = 0;
      wheelDirection = direction;
    }
    wheelAccumulator += Math.abs(delta);
    if (wheelAccumulator < wheelStepSize) return;
    event.preventDefault();
    wheelAccumulator = 0;
    onStep(direction, 'wheel');
  };

  const onPointerDown = event => {
    // FE-22: `suppressClick` was only cleared on a press this navigator claimed,
    // so a drag that ended on a button left the flag set and swallowed the next
    // real click. Reset it on *every* press, before any early return.
    suppressClick = false;
    drag = null;
    if (!dragEnabled || event.pointerType !== 'mouse' || event.button !== 0 || skip(event.target)) return;
    drag = { id: event.pointerId, startX: event.clientX, startY: event.clientY, moved: false };
    try { surface.setPointerCapture?.(event.pointerId); } catch { /* optional */ }
  };

  const onPointerMove = event => {
    if (!drag || event.pointerId !== drag.id) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.moved) {
      if (Math.abs(dx) <= DRAG_DEADZONE) return;
      if (Math.abs(dy) > Math.abs(dx)) return;
      // FE-124: the deadzone is a threshold, not travel. Move the origin to the
      // edge the pointer actually crossed, so the 10 px it took to qualify are
      // never cashed in as steps.
      drag.startX += Math.sign(dx) * DRAG_DEADZONE;
    }
    observe();
    drag.moved = true;
    suppressClick = true;
    const steps = Math.min(MAX_DRAG_STEPS_PER_MOVE, Math.trunc(Math.abs(event.clientX - drag.startX) / dragStepSize));
    if (!steps) return;
    const direction = Math.sign(event.clientX - drag.startX);
    for (let index = 0; index < steps; index++) onStep(direction, 'drag');
    drag.startX += direction * steps * dragStepSize;
  };

  const endDrag = event => {
    if (!drag || event.pointerId !== drag.id) return null;
    const ended = drag;
    drag = null;
    try { surface.releasePointerCapture?.(event.pointerId); } catch { /* optional */ }
    return ended;
  };

  const finishDrag = event => {
    const ended = endDrag(event);
    if (!ended || ended.moved) return;
    if (skip(event.target)) return;
    onActivate();
  };

  // FE-22: `pointercancel` is not a tap. It means the gesture was taken away
  // (a scroll started, the capture was lost), and running `onActivate()` there
  // launched whatever was on the stage.
  const cancelDrag = event => {
    if (!endDrag(event)) return;
    // No click follows a cancelled pointer, so nothing should be swallowed.
    suppressClick = false;
  };

  const onClick = event => {
    if (!suppressClick) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  };

  surface.addEventListener('wheel', onWheel, { passive: false });
  surface.addEventListener('pointerdown', onPointerDown);
  surface.addEventListener('pointermove', onPointerMove);
  surface.addEventListener('pointerup', finishDrag);
  surface.addEventListener('pointercancel', cancelDrag);
  surface.addEventListener('click', onClick, true);

  return {
    destroy() {
      surface.removeEventListener('wheel', onWheel);
      surface.removeEventListener('pointerdown', onPointerDown);
      surface.removeEventListener('pointermove', onPointerMove);
      surface.removeEventListener('pointerup', finishDrag);
      surface.removeEventListener('pointercancel', cancelDrag);
      surface.removeEventListener('click', onClick, true);
    },
  };
}
