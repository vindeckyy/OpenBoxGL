import { $, defaultControllerMap, prefersReducedMotion, motionMs, apiPath } from './util.js';
import { AppState, token, api, notify, nativeOpenLocalFile } from './state.js';
import { matchesKey, keyAction, readerPageHashSupported } from './pure.js';
import { registerGamepadSurface, ensureGamepadLoop, syncGamepadLoop, stopGamepadLoop, consumeGamepadButtons } from './gamepad.js';
import { t } from './i18n.js';

const PAGE_MAX = 999;
let turnTimer = 0;
// The URL the frame is actually showing; `iframe.src` stays empty because page
// turns navigate with `location.replace()` (FE-72).
let readerFrameHref = '';
let readerSettingsTimer = 0;
let pendingReaderSettings = {};
let gamepadPrevious = { left: false, right: false, back: false, play: false };

function applyReaderAppearance() {
  const settings = AppState.appSettings || {};
  const dark = (settings.reader_theme || 'light') === 'dark';
  const spread = (settings.reader_spread || 'single') === 'spread';
  $('readerFrame')?.style && ($('readerFrame').style.filter = dark ? 'invert(1) hue-rotate(180deg)' : '');
  $('readerViewport')?.classList.toggle('spread', spread);
  document.querySelectorAll('[data-reader-theme]').forEach(button => {
    button.setAttribute('aria-pressed', String((button.dataset.readerTheme === 'dark') === dark));
  });
  document.querySelectorAll('[data-reader-layout]').forEach(button => {
    button.setAttribute('aria-pressed', String((button.dataset.readerLayout === 'spread') === spread));
  });
}

function persistReaderSetting(patch) {
  AppState.appSettings = { ...(AppState.appSettings || {}), ...patch };
  pendingReaderSettings = { ...pendingReaderSettings, ...patch };
  if (readerSettingsTimer) clearTimeout(readerSettingsTimer);
  readerSettingsTimer = setTimeout(() => {
    const payload = pendingReaderSettings;
    pendingReaderSettings = {};
    readerSettingsTimer = 0;
    api('/api/settings', { method: 'POST', body: JSON.stringify(payload) })
      .then(settings => { AppState.appSettings = settings; })
      .catch(error => notify(error.message));
  }, 300);
}

function openReader(game, index, customUrl) {
  const doc = game.documents?.[index];
  if (!doc) return;
  AppState.readerPage = 1;
  AppState.readerPath = doc.path || '';
  // FE-18: remember which `documents[]` entry is on screen, so the browser-mode
  // fallback can name it to the extras launcher. A caller that supplies its own
  // URL (`customUrl`) is not reading `game.documents[index]` -- the manual reader
  // and the platform-document viewer both do -- so it gets no host fallback.
  AppState.readerHostLaunch = customUrl ? null : { id: game.id, game_id: game.game_id || '', index };
  AppState.readerUrl = customUrl || apiPath(`/api/document?id=${game.id}&index=${index}&token=${encodeURIComponent(token)}`);
  // A new document must always navigate, even though the page number stays 1.
  readerFrameHref = '';
  $('readerTitle').textContent = doc.name;
  $('readerOpenExternal').hidden = !AppState.readerPath;
  applyReaderAppearance();
  setReaderPage(1, { animate: false });
  $('readerDialog').showModal();
  // FE-19: the held Confirm/Back that opened the reader must not page or close
  // it on the first frame the surface becomes active.
  consumeGamepadButtons();
  ensureGamepadLoop();
}

function setReaderPage(page, { animate = true } = {}) {
  const previous = AppState.readerPage;
  const next = Math.min(PAGE_MAX, Math.max(1, Number(page) || 1));
  // FE-72: `frame.src` stays empty when the page is set through
  // `location.replace()` (below), so the no-op guard tested an attribute that is
  // never assigned and Page 1 was re-navigated on every open. Track the URL the
  // frame actually holds instead.
  if (next === AppState.readerPage && readerFrameHref) {
    $('readerPageLabel').textContent = `Page ${next}`;
    return;
  }
  AppState.readerPage = next;
  // FE-72: manuals and platform documents are PDFs too -- paging them without a
  // `#page=` fragment only re-rendered page 1.
  const suffix = readerPageHashSupported(AppState.readerUrl) ? `#page=${AppState.readerPage}` : '';
  const url = `${AppState.readerUrl}${suffix}`;
  const frame = $('readerFrame');
  // Assigning iframe.src pushes a session-history entry per page turn;
  // location.replace keeps Back/Exit honest instead.
  const frameWindow = frame.contentWindow;
  try {
    if (frameWindow) frameWindow.location.replace(url);
    else frame.src = url;
  } catch {
    frame.src = url;
  }
  readerFrameHref = url;
  $('readerPageLabel').textContent = `Page ${AppState.readerPage}`;
  if (animate) animateTurn(next > previous);
}

function animateTurn(forward) {
  const viewport = $('readerViewport');
  if (!viewport || typeof viewport.animate !== 'function') return;
  const reduced = prefersReducedMotion();
  if (reduced) return;
  viewport.classList.remove('reader-turn-next', 'reader-turn-prev');
  void viewport.offsetWidth;
  viewport.classList.add(forward ? 'reader-turn-next' : 'reader-turn-prev');
  clearTimeout(turnTimer);
  turnTimer = setTimeout(() => viewport.classList.remove('reader-turn-next', 'reader-turn-prev'), motionMs('--dur-fast') || 150);
}

function resetReaderFrame() {
  const frame = $('readerFrame');
  if (!frame) return;
  frame.removeAttribute('src');
  try { frame.contentWindow?.location.replace('about:blank'); } catch { /* frame not navigable */ }
  readerFrameHref = '';
  AppState.readerUrl = '';
  AppState.readerPath = '';
  AppState.readerPage = 1;
  AppState.readerHostLaunch = null;
}

function setReaderSpread(spread) {
  const value = spread === 'spread' ? 'spread' : 'single';
  $('readerViewport').classList.toggle('spread', value === 'spread');
  document.querySelectorAll('[data-reader-layout]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.readerLayout === value));
  });
  persistReaderSetting({ reader_spread: value });
}

function setReaderTheme(theme) {
  const value = theme === 'dark' ? 'dark' : 'light';
  $('readerFrame').style.filter = value === 'dark' ? 'invert(1) hue-rotate(180deg)' : '';
  document.querySelectorAll('[data-reader-theme]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.readerTheme === value));
  });
  persistReaderSetting({ reader_theme: value });
}

function openReaderExternal() {
  const path = AppState.readerPath;
  if (!path) return notify(t('notify.app.reader_no_path'));
  // FE-18: the bridge takes a `file:///` URI it can decode, while
  // `nativeOpenExternal` allows http(s) only -- so this used to fail for every
  // local document. `nativeOpenLocalFile` builds the URI (drive letter kept,
  // per-segment encoding) and `openReaderOnHost` is the browser-mode fallback.
  nativeOpenLocalFile(path)
    .then(ok => ok || openReaderOnHost())
    .then(ok => { if (!ok) notify(t('notify.app.reader_no_viewer')); })
    .catch(() => notify(t('notify.app.reader_no_viewer')));
}

// Browser-served deployments have no native bridge: the server opens the
// document with the desktop's own handler, exactly like the extras launcher.
async function openReaderOnHost() {
  const target = AppState.readerHostLaunch;
  if (!target || target.id === null || target.id === undefined || !Number.isInteger(target.index)) return false;
  try {
    await api('/api/v2/extra/launch', { method: 'POST', body: JSON.stringify({ id: target.id, game_id: target.game_id, kind: 'documents', index: target.index }) });
    return true;
  } catch { return false; }
}

document.querySelectorAll('[data-reader-layout]').forEach(button => {
  button.onclick = () => setReaderSpread(button.dataset.readerLayout);
});
document.querySelectorAll('[data-reader-theme]').forEach(button => {
  button.onclick = () => setReaderTheme(button.dataset.readerTheme);
});
$('readerPrev').onclick = () => setReaderPage(AppState.readerPage - 1);
$('readerNext').onclick = () => setReaderPage(AppState.readerPage + 1);
$('readerOpenExternal').onclick = openReaderExternal;

document.addEventListener('keydown', event => {
  if (!$('readerDialog')?.open) return;
  const target = event.target;
  if (target instanceof Element && target.closest('input,textarea,select,[contenteditable="true"]')) return;
  if (matchesKey(event, keyAction(AppState.appSettings, 'reader_prev')) || event.key === 'Home') {
    event.preventDefault();
    setReaderPage(event.key === 'Home' ? 1 : AppState.readerPage - 1);
    return;
  }
  if (matchesKey(event, keyAction(AppState.appSettings, 'reader_next')) || event.key === 'End') {
    event.preventDefault();
    setReaderPage(event.key === 'End' ? PAGE_MAX : AppState.readerPage + 1);
    return;
  }
  if (matchesKey(event, keyAction(AppState.appSettings, 'back'))) {
    event.preventDefault();
    $('readerDialog').close();
  }
});

function pollReaderGamepads() {
  // FE-19: the same guard gamepad.js::pollActiveModalDialog uses. Without it the
  // reader kept paging while the window was backgrounded.
  if (document.hidden || !document.hasFocus()) {
    stopGamepadLoop();
    return;
  }
  const pads = navigator.getGamepads ? [...navigator.getGamepads()].filter(Boolean) : [];
  let left = false, right = false, back = false, play = false;
  for (const pad of pads) {
    const mapping = { ...defaultControllerMap, ...(AppState.appSettings.controller_map || {}) };
    if (pad.buttons[14]?.pressed || (pad.axes[0] ?? 0) < -0.6) left = true;
    if (pad.buttons[15]?.pressed || (pad.axes[0] ?? 0) > 0.6) right = true;
    if (pad.buttons[mapping.back]?.pressed) back = true;
    if (pad.buttons[mapping.play]?.pressed) play = true;
  }
  if (left && !gamepadPrevious.left) setReaderPage(AppState.readerPage - 1);
  if (right && !gamepadPrevious.right) setReaderPage(AppState.readerPage + 1);
  if (back && !gamepadPrevious.back) $('readerDialog').close();
  if (play && !gamepadPrevious.play) setReaderSpread($('readerViewport').classList.contains('spread') ? 'single' : 'spread');
  gamepadPrevious = { left, right, back, play };
}

// FE-19: priority 20 put the reader *below* gamepad.js's generic modal handler
// (8), which claims every `<dialog open>` -- so this surface was unreachable dead
// code and the pad could not page, close, or toggle spread in the reader.
// Priority 6 keeps the OSK (5) on top and puts the reader above the generic
// dialog traversal it replaces.
registerGamepadSurface({
  priority: 6,
  isActive: () => Boolean($('readerDialog')?.open),
  tick: pollReaderGamepads,
});

// FE-19: latch whatever is held when the reader opens and again when it closes,
// so the Confirm that opened it does not immediately page it forward, and the
// Back that closed it does not also fire on the surface underneath.
$('readerDialog')?.addEventListener('close', () => {
  gamepadPrevious = { left: false, right: false, back: false, play: false };
  consumeGamepadButtons();
  syncGamepadLoop();
});

// Keep the pad loop awake when the reader is the only surface that needs it.
syncGamepadLoop();

export { openReader, setReaderPage, resetReaderFrame, setReaderSpread, setReaderTheme };
