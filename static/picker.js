/* picker.js — "What should I play?" smart picker dialog. */
import { $, escapeHtml } from './util.js';
import { t } from './i18n.js';
import { AppState, api, filteredGames, media, notify } from './state.js';
import { launch } from './sessions.js';
import { render, selectGame } from './library.js';
import { openDialog, closeDialog } from './dialogs.js';

    const VALID_TIMES = [0, 30, 45, 60, 90, 120];
    const VALID_MOODS = ['any', 'action', 'chill', 'story', 'retro', 'party'];
    const VALID_FAMILIARITIES = ['any', 'new', 'favorite'];

    let lastCriteria = { minutes: 0, mood: 'any', familiarity: 'any', players: 1 };
    let lastPickId = null;
    // FE-137: the pick is a round trip, and "Pick"/"Try another" can both be
    // pressed before the first answer lands. Whichever reply arrived last used to
    // win, so a stale one could replace the game the dialog had just shown.
    let pickSeq = 0;

    function closePicker() {
      // FE-137: through the shared path, so the exit animation and the focus
      // restore happen like every other dialog.
      closeDialog($('pickerDialog'));
    }

    function openPicker() {
      if (!AppState.games.length) return notify(t('picker.empty'));
      // FE-137: showModal() throws InvalidStateError on an already-open dialog.
      const dialog = $('pickerDialog');
      if (!dialog.open) openDialog(dialog);
      renderPickerControls();
      $('pickerResult').hidden = true;
      $('pickerResultEmpty').hidden = true;
      $('pickerSpinning').hidden = true;
      $('closePicker').onclick = closePicker;
      $('closePicker2').onclick = closePicker;
      $('pickerSpin').onclick = () => doPick(false);
      $('pickerRandom').onclick = () => doPick(true);
      // Prevent form submit from closing the dialog.
      $('pickerForm').onsubmit = event => { event.preventDefault(); doPick(false); };
      doPick(false);
    }

    function renderPickerControls() {
      const time = $('pickerTime');
      if (time) time.value = String(lastCriteria.minutes);
      const mood = $('pickerMood');
      if (mood) mood.value = lastCriteria.mood;
      const familiarity = $('pickerFamiliarity');
      if (familiarity) familiarity.value = lastCriteria.familiarity;
      const players = $('pickerPlayers');
      if (players) players.value = String(lastCriteria.players);
    }

    function collectPickerCriteria() {
      return {
        minutes: Number($('pickerTime')?.value || 0),
        mood: String($('pickerMood')?.value || 'any'),
        familiarity: String($('pickerFamiliarity')?.value || 'any'),
        players: Math.max(1, Math.min(8, Number($('pickerPlayers')?.value || 1))),
        scope: 'all',
        scope_name: '',
      };
    }

    async function doPick(surprise = false) {
      const request = ++pickSeq;
      if (surprise) {
        const visible = filteredGames();
        if (!visible.length) {
          $('pickerResult').hidden = true;
          $('pickerResultEmpty').hidden = false;
          return;
        }
        const game = visible[Math.floor(Math.random() * visible.length)];
        showPick({
          id: game.id,
          game_id: game.game_id || String(game.id),
          name: game.name,
          has_cover: game.has_cover,
          cover: game.cover,
          score: 0,
          reason_key: 'picker.reason.random',
          reason_params: { name: game.name },
        });
        return;
      }
      lastCriteria = collectPickerCriteria();
      $('pickerResult').hidden = true;
      $('pickerResultEmpty').hidden = true;
      $('pickerSpinning').hidden = false;
      try {
        const result = await api('/api/v2/library/pick', {
          method: 'POST',
          body: JSON.stringify(lastCriteria),
        });
        if (request !== pickSeq) return;
        $('pickerSpinning').hidden = true;
        if (!result.picks || !result.picks.length) {
          $('pickerResultEmpty').hidden = false;
          return;
        }
        const pickKey = item => String(item.game_id || item.id || '');
        const fresh = result.picks.filter(item => pickKey(item) !== String(lastPickId));
        const chosen = fresh.length ? fresh[Math.floor(Math.random() * Math.min(fresh.length, 3))] : result.picks[0];
        lastPickId = pickKey(chosen);
        showPick(chosen);
      } catch(error) {
        if (request !== pickSeq) return;
        $('pickerSpinning').hidden = true;
        notify(error.message);
      }
    }

    function showPick(pick) {
      const findPickGame = item => AppState.games.find(g =>
        (item.game_id && String(g.game_id || '') === String(item.game_id))
        || (item.id != null && String(g.id) === String(item.id))
      );
      const game = findPickGame(pick) || pick;
      const cover = game.has_cover ? `<img src="${escapeHtml(media(game, 'cover'))}" alt="" loading="lazy" decoding="async">` : '';
      const reason = t(pick.reason_key, pick.reason_params || { name: pick.name });
      const placeholder = `<div class="cover-title">${escapeHtml(pick.name)}</div>`;
      // FE-137: every locale string that reaches innerHTML goes through
      // escapeHtml, the same as the pick's own text -- `t()` returns whatever the
      // locale file holds, and a translation is data, not markup.
      $('pickerResultCard').innerHTML = `<div class="cover picker-cover">${cover || placeholder}</div><div class="picker-meta"><h3>${escapeHtml(pick.name)}</h3><p class="description">${escapeHtml(reason)}</p><div class="picker-actions"><button type="button" class="primary" id="pickerLaunch">${escapeHtml(t('picker.launch'))}</button><button type="button" class="icon-button" id="pickerAnother">${escapeHtml(t('picker.again'))}</button><button type="button" class="icon-button" id="pickerDetails">${escapeHtml(t('picker.details'))}</button></div></div>`;
      $('pickerLaunch').onclick = () => { launch(game, $('pickerLaunch')); };
      $('pickerAnother').onclick = () => doPick(false);
      $('pickerDetails').onclick = () => { const found = findPickGame(pick); if (found) { selectGame(found.id); render(); } closePicker(); };
      $('pickerResult').hidden = false;
      $('pickerResultEmpty').hidden = true;
    }

    export { openPicker };
