// Behavioural tests for static/pointer_nav.js. The navigator is DOM-free
// apart from addEventListener/removeEventListener, so a small fake surface
// exercises the wheel and drag accumulators without a browser.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createPointerNavigator } from '../../static/pointer_nav.js';

function fakeSurface() {
  const listeners = new Map();
  return {
    listeners,
    addEventListener(type, handler) {
      const list = listeners.get(type) || [];
      list.push(handler);
      listeners.set(type, list);
    },
    removeEventListener(type, handler) {
      listeners.set(type, (listeners.get(type) || []).filter(item => item !== handler));
    },
    setPointerCapture() {},
    releasePointerCapture() {},
    emit(type, event) {
      for (const handler of listeners.get(type) || []) handler(event);
    },
  };
}

const target = { closest: () => null };

// FE-124: a drag step is `max(deadzone / 2, 12 / sensitivity)` (5 px at the
// default 6), the deadzone travel is never converted into steps, and one
// pointermove advances the stage by at most one slot. The old model counted
// `12 / sensitivity` (2 px) from the pointerdown origin, so crossing the 10 px
// deadzone alone fired five steps and a 36 px flick fired eighteen.
test('drag steps are at least half the deadzone and one per pointermove', () => {
  const surface = fakeSurface();
  const steps = [];
  createPointerNavigator({ surface, sensitivity: 6, onStep: (direction, source) => steps.push([direction, source]) });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 1, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 1, clientX: 10, clientY: 0, target });
  assert.equal(steps.length, 0, 'the deadzone itself must emit nothing');
  surface.emit('pointermove', { pointerId: 1, clientX: 24, clientY: 0, target });
  assert.equal(steps.length, 1, 'a single move advances one slot, however far it travels');
  assert.deepEqual(steps[0], [1, 'drag']);
  surface.emit('pointermove', { pointerId: 1, clientX: 60, clientY: 0, target });
  assert.equal(steps.length, 2, 'one 36 px jump is still one step');
});

test('drag left uses the same step maths and still suppresses the click', () => {
  const surface = fakeSurface();
  const steps = [];
  let prevented = 0;
  createPointerNavigator({ surface, sensitivity: 6, onStep: (direction, source) => steps.push([direction, source]) });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 8, clientX: 200, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 8, clientX: 184, clientY: 0, target });
  assert.deepEqual(steps, [[-1, 'drag']]);
  surface.emit('click', { preventDefault() { prevented += 1; }, stopPropagation() {} });
  assert.equal(prevented, 1);
});

test('high sensitivity keeps the half-deadzone floor', () => {
  const surface = fakeSurface();
  const steps = [];
  createPointerNavigator({ surface, sensitivity: 20, onStep: direction => steps.push(direction) });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 9, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 9, clientX: 14, clientY: 0, target });
  assert.equal(steps.length, 0, '4 px past the deadzone is not a step at the 5 px floor');
  surface.emit('pointermove', { pointerId: 9, clientX: 16, clientY: 0, target });
  assert.equal(steps.length, 1);
});

test('wheel accumulates to 40 / sensitivity and resets on direction change', () => {
  const surface = fakeSurface();
  const steps = [];
  createPointerNavigator({ surface, sensitivity: 10, onStep: (direction, source) => steps.push([direction, source]) });
  const wheel = deltaY => ({ deltaY, deltaX: 0, deltaMode: 0, shiftKey: false, target, preventDefault() {} });
  surface.emit('wheel', wheel(2));
  surface.emit('wheel', wheel(1));
  assert.equal(steps.length, 0);
  surface.emit('wheel', wheel(1));
  assert.deepEqual(steps, [[1, 'wheel']]);
  surface.emit('wheel', wheel(-2));
  assert.equal(steps.length, 1);
  surface.emit('wheel', wheel(-2));
  assert.deepEqual(steps[1], [-1, 'wheel']);
});

test('shift+wheel pages and suppress happens only after a drag', () => {
  const surface = fakeSurface();
  const pages = [];
  const steps = [];
  createPointerNavigator({ surface, sensitivity: 6, onStep: (direction, source) => steps.push([direction, source]), onPage: direction => pages.push(direction) });
  surface.emit('wheel', { deltaY: 120, deltaX: 0, deltaMode: 0, shiftKey: true, target, preventDefault() {} });
  assert.deepEqual(pages, [1]);
  assert.equal(steps.length, 0);
  let prevented = false;
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 2, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 2, clientX: 30, clientY: 0, target });
  surface.emit('click', { preventDefault() { prevented = true; }, stopPropagation() {} });
  assert.equal(prevented, true);
});

// FE-22: a cancelled pointer is not a tap, an excluded overlay never activates
// the stage, and a stale suppressClick must not swallow the next real click.
test('pointercancel never activates and clears the click suppressor', () => {
  const surface = fakeSurface();
  let activations = 0;
  let prevented = 0;
  createPointerNavigator({ surface, onActivate: () => { activations += 1; } });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 3, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 3, clientX: 40, clientY: 0, target });
  surface.emit('pointercancel', { pointerId: 3, target });
  assert.equal(activations, 0, 'pointercancel must not be treated as a tap');
  surface.emit('click', { preventDefault() { prevented += 1; }, stopPropagation() {} });
  assert.equal(prevented, 0, 'nothing follows a cancelled pointer, so no click is swallowed');
});

test('isIgnored keeps overlay presses from activating the surface', () => {
  const surface = fakeSurface();
  let activations = 0;
  const steps = [];
  const overlay = { closest: () => null };
  createPointerNavigator({
    surface,
    isIgnored: element => element === overlay,
    onActivate: () => { activations += 1; },
    onStep: (direction, source) => steps.push([direction, source]),
  });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 4, clientX: 0, clientY: 0, target: overlay });
  surface.emit('pointerup', { pointerId: 4, target: overlay });
  assert.equal(activations, 0, 'a press inside an excluded overlay must not activate');
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 5, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 5, clientX: 24, clientY: 0, target });
  assert.equal(steps.length, 1, 'the stage itself still drags');
});

test('a drag that ends on a button does not suppress the next click', () => {
  const surface = fakeSurface();
  let prevented = 0;
  const button = { closest: () => ({}) };
  createPointerNavigator({ surface });
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 6, clientX: 0, clientY: 0, target });
  surface.emit('pointermove', { pointerId: 6, clientX: 30, clientY: 0, target });
  // The next press lands on a control this navigator ignores.
  surface.emit('pointerdown', { pointerType: 'mouse', button: 0, pointerId: 7, clientX: 0, clientY: 0, target: button });
  surface.emit('pointerup', { pointerId: 7, target: button });
  surface.emit('click', { preventDefault() { prevented += 1; }, stopPropagation() {} });
  assert.equal(prevented, 0, 'the button click after an ignored press must reach its handler');
});
