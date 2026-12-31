/* party.js — Game Night Big Box party mode: setup, wheel, up-next, launch. */
import { $, escapeHtml, motionMs } from './util.js';
import { t } from './i18n.js';
import { AppState, api, media, notify, coverSource } from './state.js';
import { launch } from './sessions.js';

const WHEEL_COLORS = ['var(--brand)', 'var(--accent)', 'var(--active)', 'var(--focus)'];
const SESSION_LENGTHS = [0, 15, 30, 45, 60, 90, 120];

let players = 2;
let minutes = 0;
let query = '';
let decks = [];
let selectedDeck = '';
let deckNameDraft = '';
let lastSeed = '';
let queue = [];
let queueIndex = 0;
let queueGames = [];
let spun = false;
let spinning = false;
let currentRotation = 0;
let keyHandler = null;
// FE-79: the spin's settle timer and its ticket. The id used to be dropped, so
// closing Party, rebuilding the queue, or starting the next round mid-spin let the
// old timeout fire into the new view and overwrite `spinning`/`spun`.
let spinTimer = 0;
let spinGeneration = 0;

function cancelWheelSpin() {
  spinGeneration += 1;
  if (spinTimer) {
    window.clearTimeout(spinTimer);
    spinTimer = 0;
  }
  spinning = false;
}

function partyOverlayOpen() {
  return Boolean($('partyOverlay') && !$('partyOverlay').hidden && !$('bigBox').hidden);
}

function clampPlayers(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 2;
  return Math.max(2, Math.min(8, Math.round(n)));
}

// FE-126: one stepper for the session length, shared by the keyboard and the
// gamepad. `minutes` is always one of SESSION_LENGTHS, and an unknown value
// (a deck saved before the list changed) starts from the first entry.
function stepMinutes(delta) {
  const at = SESSION_LENGTHS.indexOf(minutes);
  const from = at < 0 ? 0 : at;
  const next = SESSION_LENGTHS[Math.max(0, Math.min(SESSION_LENGTHS.length - 1, from + delta))];
  if (next === minutes) return;
  minutes = next;
  selectedDeck = '';
  renderSetup();
}

function resolveQueueGames() {
  const byId = new Map();
  for (const game of AppState.games || []) {
    byId.set(String(game.game_id || ''), game);
    byId.set(String(game.id || ''), game);
  }
  queueGames = queue.map(id => byId.get(String(id))).filter(Boolean);
}

// FE-81: a queued game that was deleted, hidden, or filtered out of
// `AppState.games` drops out of `queueGames`, so the index the server handed
// back (and the index we kept) can point past the end. Every render path reads
// the game through here, so the wheel never draws an undefined winner and
// `#partyPrimary` never stays on "Spinning…".
function currentGame() {
  const last = queueGames.length - 1;
  if (last < 0) return null;
  const index = Math.trunc(Number(queueIndex));
  queueIndex = Number.isFinite(index) ? Math.max(0, Math.min(last, index)) : 0;
  return queueGames[queueIndex];
}

function openParty() {
  if ($('bigBoxMenu')) $('bigBoxMenu').hidden = true;
  players = clampPlayers(AppState.appSettings.party_players || 2);
  minutes = 0;
  query = '';
  selectedDeck = '';
  deckNameDraft = '';
  lastSeed = '';
  queue = [];
  queueIndex = 0;
  queueGames = [];
  cancelWheelSpin();
  spun = false;
  $('partyOverlay').hidden = false;
  renderSetup();
  loadDecks().then(() => {
    if (isSetupView() && $('partyOverlay') && !$('partyOverlay').hidden) renderSetup();
  });
  if (!keyHandler) {
    keyHandler = event => partyKeydown(event);
    // Capture phase: the overlay swallows keys so Big Box navigation
    // (arrows/Enter/Escape on #bigBox) does not fire underneath it.
    document.addEventListener('keydown', keyHandler, true);
  }
  $('partyBuild')?.focus();
}

function closeParty() {
  cancelWheelSpin();
  if ($('partyOverlay')) $('partyOverlay').hidden = true;
  if (keyHandler) {
    document.removeEventListener('keydown', keyHandler, true);
    keyHandler = null;
  }
  if ($('bigBox') && !$('bigBox').hidden) $('bigBox').focus();
}

function partyKeydown(event) {
  if (!partyOverlayOpen()) {
    // Big Box closed under us: drop the listener.
    if ($('partyOverlay') && !$('partyOverlay').hidden) closeParty();
    return;
  }
  event.stopPropagation();
  if (event.key === 'Escape') {
    event.preventDefault();
    closeParty();
    return;
  }
  const tag = (document.activeElement?.tagName || '').toUpperCase();
  // A focused button keeps its own Enter click (Close, Rebuild, Next, -/+);
  // only Enter elsewhere in the overlay triggers the primary action.
  if (event.key === 'Enter' && tag !== 'BUTTON') {
    event.preventDefault();
    primaryAction();
    return;
  }
  if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
  if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
    event.preventDefault();
    if (isSetupView()) {
      players = clampPlayers(players + (event.key === 'ArrowRight' ? 1 : -1));
      renderSetup();
    }
  } else if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
    event.preventDefault();
    if (isSetupView()) stepMinutes(event.key === 'ArrowDown' ? 1 : -1);
  } else if (event.key.toLowerCase() === 'n' && !isSetupView()) {
    event.preventDefault();
    nextRound();
  }
}

/* Gamepad entry point, called from pollBigBoxGamepads edge detection in bigbox.js:
 * left/right adjust setup values, play = primary (build/spin/launch),
 * back = close, menu = exit to the Big Box menu. */
function partyGamepad(edge) {
  if (edge('back')) {
    closeParty();
    return;
  }
  if (edge('menu')) {
    closeParty();
    import('./bigbox.js').then(mod => mod.openBigBoxMenu()).catch(() => {});
    return;
  }
  if (!isSetupView() && (edge('up') || edge('down'))) {
    if (edge('up')) nextRound();
    return;
  }
  if (isSetupView() && (edge('up') || edge('down'))) {
    // FE-126: the keyboard could step the session length and a pad could not, so
    // a controller-only setup was stuck on the default length.
    stepMinutes(edge('down') ? 1 : -1);
    return;
  }
  if ((edge('left') || edge('right')) && isSetupView()) {
    players = clampPlayers(players + (edge('right') ? 1 : -1));
    renderSetup();
    return;
  }
  if (edge('play')) primaryAction();
}

function isSetupView() {
  return !queue.length;
}

function primaryAction() {
  if (isSetupView()) {
    if (!spinning) buildQueue();
    return;
  }
  if (spinning) return;
  if (!spun) {
    spinWheel();
    return;
  }
  launchWinner();
}

async function loadDecks() {
  try {
    const result = await api('/api/v2/party/decks');
    decks = Array.isArray(result.decks) ? result.decks : [];
  } catch { decks = []; }
}

async function saveDeck() {
  const name = $('partyDeckName')?.value.trim() || '';
  if (!name) { notify(t('party.deck_name_required')); return; }
  try {
    const result = await api('/api/v2/party/decks', {
      method: 'POST',
      body: JSON.stringify({ name, query, players, minutes }),
    });
    selectedDeck = result.deck?.name || name;
    deckNameDraft = selectedDeck;
    await loadDecks();
    renderSetup();
    notify(t('party.deck_saved', { name: selectedDeck }));
  } catch (error) { notify(error.message); }
}

async function deleteDeck() {
  if (!selectedDeck) return;
  try {
    await api('/api/v2/party/decks/delete', {
      method: 'POST',
      body: JSON.stringify({ name: selectedDeck }),
    });
    notify(t('party.deck_deleted', { name: selectedDeck }));
    selectedDeck = '';
    deckNameDraft = '';
    await loadDecks();
    renderSetup();
  } catch (error) { notify(error.message); }
}

function setupHtml() {
  const lengthOptions = SESSION_LENGTHS.map(m =>
    `<option value="${m}"${m === minutes ? ' selected' : ''}>${m === 0 ? escapeHtml(t('party.minutes_any')) : `${m} min`}</option>`).join('');
  const deckOptions = ['<option value="">' + escapeHtml(t('party.deck_custom')) + '</option>']
    .concat(decks.map(deck => `<option value="${escapeHtml(deck.name)}"${deck.name === selectedDeck ? ' selected' : ''}>${escapeHtml(deck.name)}</option>`))
    .join('');
  return `<div class="party-panel" role="dialog" aria-label="${escapeHtml(t('party.title'))}">
    <div class="dialog-head"><h2>${escapeHtml(t('party.title'))}</h2><button type="button" id="closeParty" aria-label="${escapeHtml(t('party.close'))}">×</button></div>
    <p class="description">${escapeHtml(t('party.hint'))}</p>
    <div class="party-setup">
      <label class="field"><span>${escapeHtml(t('party.deck'))}</span><select id="partyDeck">${deckOptions}</select></label>
      <label class="field"><span>${escapeHtml(t('party.players'))}</span>
        <span class="party-stepper"><button type="button" id="partyFewer" aria-label="−">−</button><strong id="partyPlayers">${players}</strong><button type="button" id="partyMore" aria-label="+">+</button></span>
      </label>
      <label class="field"><span>${escapeHtml(t('party.minutes'))}</span><select id="partyMinutes">${lengthOptions}</select></label>
      <label class="field wide"><span>${escapeHtml(t('party.filter'))}</span><input id="partyQuery" value="${escapeHtml(query)}" placeholder="${escapeHtml(t('party.filter_hint'))}"></label>
    </div>
    <div class="extras party-deck-actions">
      <input id="partyDeckName" value="${escapeHtml(deckNameDraft)}" placeholder="${escapeHtml(t('party.deck_name'))}" aria-label="${escapeHtml(t('party.deck_name'))}">
      <button type="button" class="icon-button" id="partySaveDeck">${escapeHtml(t('party.deck_save'))}</button>
      <button type="button" class="icon-button" id="partyDeleteDeck"${selectedDeck ? '' : ' hidden'}>${escapeHtml(t('party.deck_delete'))}</button>
    </div>
    <div class="dialog-actions">
      <button type="button" class="icon-button" id="closeParty2">${escapeHtml(t('party.close'))}</button>
      <button type="button" class="primary" id="partyBuild">${escapeHtml(t('party.build'))}</button>
    </div>
    <div id="partyStatus" class="description" role="status"></div>
  </div>`;
}

function wheelHtml() {
  return `<div class="party-panel party-wheel-panel" role="dialog" aria-label="${escapeHtml(t('party.title'))}">
    <div class="dialog-head"><h2>${escapeHtml(t('party.title'))}</h2><button type="button" id="closeParty" aria-label="${escapeHtml(t('party.close'))}">×</button></div>
    <div class="party-stage">
      <div class="party-wheel-wrap">
        <div class="party-pointer" aria-hidden="true"></div>
        <div class="party-wheel" id="partyWheel"></div>
        <div class="party-hub" id="partyHub"></div>
      </div>
      <div class="party-side">
        <div id="partyWinner" class="party-winner"></div>
        <div class="party-upnext"><h3>${escapeHtml(t('party.up_next'))}</h3><div id="partyUpNext" class="party-upnext-strip"></div></div>
        <div class="dialog-actions party-actions">
          <button type="button" class="icon-button" id="partyRebuild">${escapeHtml(t('party.rebuild'))}</button>
          <button type="button" class="icon-button" id="partyNext">${escapeHtml(t('party.next_round'))}</button>
          <button type="button" class="primary" id="partyPrimary">${escapeHtml(t('party.spin'))}</button>
        </div>
        <div class="extras"><span id="partySeed" class="description"></span><button type="button" class="icon-button" id="partyCopySeed" hidden>${escapeHtml(t('party.copy_seed'))}</button></div>
        <div id="partyStatus" class="description" role="status"></div>
      </div>
    </div>
  </div>`;
}

function renderSetup() {
  $('partyOverlay').innerHTML = setupHtml();
  $('closeParty').onclick = closeParty;
  $('closeParty2').onclick = closeParty;
  $('partyDeck').onchange = event => {
    const name = event.target.value;
    selectedDeck = name;
    const deck = decks.find(item => item.name === name);
    if (deck) {
      players = clampPlayers(deck.players);
      minutes = Number(deck.minutes) || 0;
      query = String(deck.query || '');
      deckNameDraft = deck.name;
    } else {
      query = '';
      deckNameDraft = '';
    }
    renderSetup();
  };
  // FE-126: dropping the deck selection has to take the Delete button with it.
  // Editing the filter or the length cleared `selectedDeck` (and the select) but
  // left `#partyDeleteDeck` on screen, and pressing it called deleteDeck() with
  // nothing selected, which returned without a word.
  const clearDeckSelection = () => {
    selectedDeck = '';
    if ($('partyDeck')) $('partyDeck').value = '';
    if ($('partyDeleteDeck')) $('partyDeleteDeck').hidden = true;
  };
  $('partyQuery').oninput = event => {
    query = event.target.value;
    clearDeckSelection();
  };
  $('partyDeckName').oninput = event => { deckNameDraft = event.target.value; };
  $('partyFewer').onclick = () => { selectedDeck = ''; players = clampPlayers(players - 1); renderSetup(); $('partyBuild')?.focus(); };
  $('partyMore').onclick = () => { selectedDeck = ''; players = clampPlayers(players + 1); renderSetup(); $('partyBuild')?.focus(); };
  $('partyMinutes').onchange = event => { minutes = Number(event.target.value) || 0; clearDeckSelection(); };
  $('partySaveDeck').onclick = () => saveDeck();
  $('partyDeleteDeck').onclick = () => deleteDeck();
  $('partyBuild').onclick = () => buildQueue();
}

async function buildQueue() {
  if (spinning) return;
  spinning = true;
  const status = $('partyStatus');
  if (status) status.textContent = t('common.loading');
  try {
    const result = await api('/api/v2/party/queue', {
      method: 'POST',
      body: JSON.stringify({ players, minutes, query }),
    });
    queue = Array.isArray(result.queue) ? result.queue.map(String) : [];
    lastSeed = String(result.seed || '');
    queueIndex = 0;
    spun = false;
    if (!queue.length) {
      if (status) status.textContent = result.matched === 0 ? t('party.no_matches') : (result.empty_reason || t('party.empty'));
      return;
    }
    resolveQueueGames();
    if (!queueGames.length) {
      if (status) status.textContent = t('party.empty');
      queue = [];
      return;
    }
    renderWheel();
  } catch (error) {
    if (status) status.textContent = error.message;
    else notify(error.message);
  } finally {
    spinning = false;
  }
}

function wheelGradient() {
  const n = queueGames.length;
  const seg = 360 / n;
  const stops = queueGames.map((_, i) =>
    `${WHEEL_COLORS[i % WHEEL_COLORS.length]} ${(i * seg).toFixed(2)}deg ${((i + 1) * seg).toFixed(2)}deg`).join(', ');
  // FE-80: `conic-gradient` measures 0deg at 12 o'clock and runs clockwise —
  // the same origin the slice labels (`rotate(i * seg + seg / 2)`) and
  // `spinWheel()`'s settle maths use. `from -90deg` rotated the colour bands a
  // quarter turn off their labels for every wheel.
  return `conic-gradient(from 0deg, ${stops})`;
}

function renderWheel() {
  // FE-79: a rebuild replaces the wheel element, so any settle still queued would
  // spin a wheel that no longer exists.
  cancelWheelSpin();
  $('partyOverlay').innerHTML = wheelHtml();
  $('closeParty').onclick = closeParty;
  $('partyRebuild').onclick = () => { cancelWheelSpin(); queue = []; spun = false; renderSetup(); };
  $('partyNext').onclick = () => nextRound();
  $('partyPrimary').onclick = () => primaryAction();
  const seedElement = $('partySeed');
  const copySeed = $('partyCopySeed');
  if (seedElement) seedElement.textContent = lastSeed ? t('party.seed', { seed: lastSeed }) : '';
  if (copySeed) {
    copySeed.hidden = !lastSeed;
    copySeed.onclick = () => {
      navigator.clipboard?.writeText(lastSeed).then(() => notify(t('party.seed_copied'))).catch(() => {});
    };
  }
  const wheel = $('partyWheel');
  wheel.style.background = wheelGradient();
  renderWheelLabels();
  wheel.style.transform = 'rotate(0deg)';
  currentRotation = 0;
  renderHub();
  renderUpNext();
  syncPrimary();
  $('partyPrimary')?.focus();
}

// FE-126: the slice labels are the only part of the wheel that depends on the
// locale. Rebuilding the whole wheel to retranslate them reset its rotation to
// 0° and put "Spin" back on the primary button while `spun` still said the round
// was settled.
function renderWheelLabels() {
  const wheel = $('partyWheel');
  if (!wheel || !queueGames.length) return;
  const n = queueGames.length;
  const seg = 360 / n;
  const labelCount = Math.min(n, 12);
  let labels = '';
  for (let i = 0; i < labelCount; i++) {
    const angle = i * seg + seg / 2;
    labels += `<span class="party-slice-label" style="transform: rotate(${angle.toFixed(2)}deg) translateY(-9.5rem)">${escapeHtml(queueGames[i].name)}</span>`;
  }
  wheel.innerHTML = labels;
}

function renderHub() {
  const hub = $('partyHub');
  if (!hub) return;
  const game = currentGame();
  hub.innerHTML = game ? `<strong>${escapeHtml(game.name)}</strong><small>${escapeHtml(game.platform || '')}</small>` : '';
}

function coverThumb(game) {
  if (game.has_cover) {
    return `<img src="${escapeHtml(coverSource(game))}" alt="" loading="lazy" decoding="async">`;
  }
  return `<span class="cover-title">${escapeHtml((game.name || '?').slice(0, 1))}</span>`;
}

function renderUpNext() {
  const strip = $('partyUpNext');
  if (!strip) return;
  const n = queueGames.length;
  let html = '';
  for (let k = 1; k <= Math.min(3, n - 1); k++) {
    const game = queueGames[(queueIndex + k) % n];
    html += `<div class="cover party-cover" title="${escapeHtml(game.name)}">${coverThumb(game)}</div>`;
  }
  strip.innerHTML = html || `<span class="description">${escapeHtml(t('party.only_one'))}</span>`;
}

function setPrimary(label) {
  const btn = $('partyPrimary');
  if (btn) btn.textContent = label;
}

// FE-126: the primary button's label is a projection of the wheel's state, not a
// reset. Every render path used to write "Spin" unconditionally, which left a
// settled round offering "Spin" while `spun` made the press launch the winner.
function primaryLabel() {
  if (spinning) return t('party.spinning');
  if (spun) return t('party.launch');
  return t('party.spin');
}

function syncPrimary() {
  setPrimary(primaryLabel());
}

function renderWinner() {
  const el = $('partyWinner');
  const game = currentGame();
  if (!el || !game) return;
  el.innerHTML = `<div class="hero-kicker">${escapeHtml(t('party.winner'))}</div><h3>${escapeHtml(game.name)}</h3>`;
  renderHub();
  renderUpNext();
  syncPrimary();
}

function spinWheel() {
  if (spinning || spun) return;
  // FE-81: the index may have drifted past the end while the queue changed;
  // resolve (and clamp) the winner before the wheel commits to an angle.
  if (!currentGame()) return;
  spinning = true;
  syncPrimary();
  const n = queueGames.length;
  const seg = 360 / n;
  // Pointer sits at the top; rotate so the winner segment center lands under it.
  const target = currentRotation + 360 * 5 + (((-(queueIndex + 0.5) * seg - currentRotation) % 360 + 360) % 360);
  currentRotation = target;
  const wheel = $('partyWheel');
  const spinMs = motionMs('--dur-spin');
  wheel.style.transition = 'transform var(--dur-spin) var(--ease-out)';
  // Force style recalc so the transition runs from the current angle.
  void wheel.offsetWidth;
  wheel.style.transform = `rotate(${target.toFixed(2)}deg)`;
  const spinGen = ++spinGeneration;
  spinTimer = window.setTimeout(() => {
    spinTimer = 0;
    // FE-79: the overlay may have closed or restarted the wheel while the
    // transition ran; a stale settle must not claim the spin.
    if (spinGen !== spinGeneration || !partyOverlayOpen()) { spinning = false; return; }
    spinning = false;
    spun = true;
    renderWinner();
  }, spinMs + 60);
}

function launchWinner() {
  const game = currentGame();
  if (!game) return;
  launch(game, $('partyPrimary'));
}

async function nextRound() {
  if (spinning || isSetupView()) return;
  // FE-79: a settle still queued from the previous round would run after this one
  // re-indexed the queue and re-rendered the wheel.
  cancelWheelSpin();
  spinning = true;
  try {
    const result = await api('/api/v2/party/next', { method: 'POST' });
    queueIndex = Number(result.index) || 0;
    resolveQueueGames();
    spun = false;
    if (!queueGames.length) {
      // FE-81: every queued game left the library between rounds. Return to
      // setup with the reason rather than rendering a wheel with no slices and
      // a dead primary button.
      queue = [];
      renderSetup();
      const status = $('partyStatus');
      if (status) status.textContent = t('party.empty');
      return;
    }
    renderWheel();
  } catch (error) {
    notify(error.message);
  } finally {
    spinning = false;
  }
}

if (typeof document !== 'undefined') {
  document.addEventListener('localechange', () => {
    if (!partyOverlayOpen() || spinning) return;
    if (isSetupView()) renderSetup();
    // FE-126: a language switch only needs new strings; transcribing the wheel
    // and re-deriving the button label keeps the round the user is looking at.
    else { renderHub(); renderWheelLabels(); syncPrimary(); renderUpNext(); }
  });
}

export { openParty, closeParty, partyOverlayOpen, partyGamepad };
