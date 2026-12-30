/* Big Box & modal on-screen keyboard (F5c + 3.2 D4): d-pad-navigable QWERTY + symbols grid.
 *
 * Opens for #bigBoxHybridSearch OR any text field inside an active modal
 * (<dialog open>, e.g., Recap bookmark reminder) by mounting `#bigBoxOsk`
 * directly inside that modal's top layer and restoring it to `#bigBox` on
 * close. Registers at priority 5 (innermost layer) via the unified loop in
 * gamepad.js and consumes held buttons on open/close so Back/Confirm never
 * fires twice.
 */
import { $ } from './util.js';
import { AppState } from './state.js';
import { t } from './i18n.js';
import {
  registerGamepadSurface,
  ensureGamepadLoop,
  firstConnectedGamepad,
  readGamepadState,
  consumeGamepadButtons,
} from './gamepad.js';

const LETTER_ROWS = [
  ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0'],
  ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p'],
  ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l'],
  ['z', 'x', 'c', 'v', 'b', 'n', 'm'],
];
const SYMBOL_ROWS = [
  ['!', '@', '#', '$', '%', '^', '&', '*', '(', ')'],
  ['-', '_', '=', '+', '[', ']', '{', '}', ';', ':'],
  ['\'', '"', ',', '.', '/', '?', '\\', '|', '~'],
];

let oskPage = 'letters';
let oskRow = 0;
let oskCol = 0;
let oskTarget = null;
let oskPrev = {};
let oskButtons = [];
let oskHomeParent = null;
let oskMountedModal = null;

function oskRows() {
  const chars = oskPage === 'symbols' ? SYMBOL_ROWS : LETTER_ROWS;
  const rows = chars.map(row => row.map(char => ({ label: char, char })));
  rows.push([
    { label: oskPage === 'symbols' ? t('bigbox.osk_letters') : t('bigbox.osk_symbols'), action: 'toggle', wide: true },
    { label: t('bigbox.osk_space'), action: 'space', wide: true },
    { label: '⌫', action: 'backspace' },
    { label: '✓', action: 'close' },
  ]);
  return rows;
}

function highlightOsk() {
  oskButtons.forEach((row, r) => row.forEach((button, c) => {
    button.classList.toggle('osk-selected', r === oskRow && c === oskCol);
  }));
}

function renderOsk() {
  const mount = $('bigBoxOsk');
  if (!mount) return;
  mount.innerHTML = '';
  const title = document.createElement('div');
  title.className = 'osk-title';
  title.textContent = t('bigbox.osk_title');
  mount.appendChild(title);
  const grid = document.createElement('div');
  grid.className = 'osk-grid';
  oskButtons = [];
  oskRows().forEach((row, r) => {
    const rowEl = document.createElement('div');
    rowEl.className = 'osk-row';
    const buttonRow = [];
    row.forEach((key, c) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = `osk-key${key.wide ? ' osk-wide' : ''}`;
      button.textContent = key.label;
      // Keep DOM focus in the input: the gamepad cursor is visual only.
      button.addEventListener('mousedown', event => event.preventDefault());
      button.addEventListener('click', () => activateOskKey(r, c));
      rowEl.appendChild(button);
      buttonRow.push(button);
    });
    grid.appendChild(rowEl);
    oskButtons.push(buttonRow);
  });
  mount.appendChild(grid);
  highlightOsk();
}

// FE-27: `<input type="number">` and `type="date"` throw
// `DOMException: InvalidStateError` on a `selectionStart` read, so typing through
// the on-screen keyboard into a numeric field killed the OSK mid-word. Read the
// caret defensively and fall back to appending at the end.
function oskSelection(input, value) {
  try {
    const start = input.selectionStart;
    const end = input.selectionEnd;
    if (Number.isInteger(start) && Number.isInteger(end)) return { start, end };
  } catch { /* non-text input: no selection API */ }
  return { start: value.length, end: value.length };
}

function emitOskText(text) {
  const input = oskTarget;
  if (!input) return;
  const value = input.value || '';
  const { start, end } = oskSelection(input, value);
  input.value = value.slice(0, start) + text + value.slice(end);
  const caret = start + text.length;
  try { input.setSelectionRange(caret, caret); } catch { /* non-text input */ }
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
}

function backspaceOsk() {
  const input = oskTarget;
  if (!input) return;
  const value = input.value || '';
  const { start, end } = oskSelection(input, value);
  let next = start;
  if (start !== end) {
    input.value = value.slice(0, start) + value.slice(end);
  } else if (start > 0) {
    input.value = value.slice(0, start - 1) + value.slice(end);
    next = start - 1;
  }
  try { input.setSelectionRange(next, next); } catch { /* non-text input */ }
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
}

function activateOskKey(row, col) {
  const key = oskRows()[row]?.[col];
  if (!key) return;
  if (key.char) emitOskText(key.char);
  else if (key.action === 'space') emitOskText(' ');
  else if (key.action === 'backspace') backspaceOsk();
  else if (key.action === 'toggle') {
    oskPage = oskPage === 'symbols' ? 'letters' : 'symbols';
    oskRow = 0;
    oskCol = 0;
    renderOsk();
  } else if (key.action === 'close') closeOsk(true);
}

function moveOsk(rowDelta, colDelta) {
  const rows = oskRows();
  oskRow = Math.max(0, Math.min(rows.length - 1, oskRow + rowDelta));
  oskCol = Math.max(0, Math.min(rows[oskRow].length - 1, oskCol + colDelta));
  highlightOsk();
}

function pollOsk() {
  if (document.hidden || !document.hasFocus()) return;
  const pad = firstConnectedGamepad();
  if (!pad) return;
  const current = readGamepadState(pad);
  const edge = action => Boolean(current[action]) && !oskPrev[action];
  if (edge('up')) moveOsk(-1, 0);
  if (edge('down')) moveOsk(1, 0);
  if (edge('left')) moveOsk(0, -1);
  if (edge('right')) moveOsk(0, 1);
  if (edge('play')) activateOskKey(oskRow, oskCol);
  if (edge('back')) {
    closeOsk(true);
    return;
  }
  if (Object.keys(current).some(edge)) AppState.bigBoxLastInput = performance.now();
  oskPrev = current;
}

function oskVisible() {
  const mount = $('bigBoxOsk');
  if (!mount || mount.hidden) return false;
  if (oskMountedModal && oskMountedModal.open && oskMountedModal.contains(mount)) return true;
  const box = $('bigBox');
  return Boolean(box && !box.hidden);
}

function restoreOskHome(mount) {
  if (oskHomeParent && mount && mount.parentElement !== oskHomeParent) {
    oskHomeParent.appendChild(mount);
  }
  mount?.classList.remove('bigbox-osk-modal');
  oskMountedModal = null;
}

/** Open the keyboard feeding `target` (defaults to the Big Box search).
 *  When `target` lives inside an open `<dialog>`, mounts the keyboard inside
 *  that modal so it stays interactive in the browser's top layer.
 */
export function openOsk(target) {
  oskTarget = target || $('bigBoxHybridSearch');
  if (!oskTarget) return;
  const mount = $('bigBoxOsk');
  if (!mount) return;
  if (!oskHomeParent) oskHomeParent = mount.parentElement;
  const activeModal = oskTarget.closest?.('dialog[open]') || null;
  if (activeModal) {
    oskMountedModal = activeModal;
    mount.classList.add('bigbox-osk-modal');
    if (mount.parentElement !== activeModal) activeModal.appendChild(mount);
    activeModal.addEventListener('close', () => {
      if (oskMountedModal === activeModal) closeOsk(false);
    }, { once: true });
  } else {
    restoreOskHome(mount);
  }
  oskPage = 'letters';
  oskRow = 0;
  oskCol = 0;
  oskPrev = readGamepadState(firstConnectedGamepad());
  renderOsk();
  mount.hidden = false;
  AppState.bigBoxLastInput = performance.now();
  consumeGamepadButtons();
  ensureGamepadLoop();
}

/** Close the keyboard; when `returnFocus` is true, return focus cleanly. */
export function closeOsk(returnFocus) {
  const mount = $('bigBoxOsk');
  const prevModal = oskMountedModal;
  const prevTarget = oskTarget;
  if (mount) {
    mount.hidden = true;
    restoreOskHome(mount);
  }
  if (returnFocus) {
    if (prevModal && prevModal.open) {
      try { prevTarget?.focus?.(); } catch { /* detached */ }
    } else {
      try { prevTarget?.blur(); } catch { /* already detached */ }
      $('bigBox')?.focus();
    }
  }
  oskTarget = null;
  oskPrev = {};
  AppState.bigBoxLastInput = performance.now();
  consumeGamepadButtons();
}

export function oskIsOpen() {
  return oskVisible();
}

registerGamepadSurface({ priority: 5, isActive: oskVisible, tick: pollOsk });

if (typeof document !== 'undefined') {
  const search = $('bigBoxHybridSearch');
  search?.addEventListener('focus', () => openOsk(search));
  search?.addEventListener('blur', event => {
    if (!event.relatedTarget?.closest?.('#bigBoxOsk')) closeOsk(false);
  });
  document.addEventListener('openbox:open-osk', event => {
    const target = event?.detail?.target;
    if (target instanceof HTMLElement) openOsk(target);
  });
}
