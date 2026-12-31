import { $, escapeHtml, defaultControllerMap, recentActivityValue, prefersReducedMotion, apiPath } from './util.js';
import { firstEdge, wheelStepAllowed, screenSaverStats } from './pure.js';
import { AppState, media, coverSource, filteredGames, api, token, notify, gameForSession, nativeFullscreen, nativeFullscreenOn, nativePickFolder, platformCategoryFor } from './state.js';
import { createPointerNavigator } from './pointer_nav.js';
import { readBattery, batteryLabel } from './battery.js';
import { configureThemeSounds, startThemeMusic, stopThemeMusic, playThemeSound } from './sfx.js';
import { refresh, getDerivedContinueShelf, launchResumeCheckpoint, launchBookmarkSnapshot, isRestrictedContext, isHistoryTrackingEnabled, shelfSourceLabel } from './library.js';
import { launch, openSessions } from './sessions.js';
import { openReader } from './reader.js';
import { loadAchievements, renderAchievementTabs } from './metadata.js';
import { openDialog } from './dialogs.js';
import { installGameyfin, uninstallGameyfin } from './storefront.js';
import { applyMoodForGame, clearMood } from './mood.js';
import { openParty, closeParty, partyOverlayOpen, partyGamepad } from './party.js';
import { captureMomentInteractive } from './moments.js';
import { captureClip } from './clips.js';
import { openSetupCenter } from './setup.js';
import { t } from './i18n.js';
import { registerGamepadSurface, ensureGamepadLoop, stopGamepadLoop, syncGamepadLoop, consumeGamepadButtons } from './gamepad.js';
import { oskIsOpen, closeOsk } from './osk.js';
import { isResumeCheckpointReady, isBookmarkSnapshotLoadable, momentScreenshotIndex, formatShortShelfDate } from './continue_shelf.js';
import { dnaSearchMode, setDnaSearchMode, scheduleBigBoxSmartSearch, cancelBigBoxSmartSearch, dnaMoreLikeThisBigBox } from './dna.js';
import { renderCoverModel, bindCoverModel, coverModelFor } from './model3d.js';



const ACTION_ORDER = ['pause', 'menu', 'back', 'play', 'favorite', 'random', 'pageLeft', 'pageRight'];
let pointerNavigator = null;
let pointerNavigatorConfig = '';
// FE-77: `configureThemeSounds()` awaits an API call, so its `.then(startThemeMusic)`
// could fire after Big Box was closed -- theme music looping over the desktop.
// Every open bumps the ticket and every close retires it.
let themeSoundGen = 0;

function startBigBoxThemeMusic(gen) {
  if (gen !== themeSoundGen) return;
  if (!$('bigBox') || $('bigBox').hidden) return;
  startThemeMusic();
}

function backHoldSeconds() {
  const value = Number(AppState.appSettings.bigbox_back_hold_seconds);
  return Number.isFinite(value) ? Math.min(2, Math.max(0, value)) : 0.8;
}
function startBigBoxBack() {
  playThemeSound('back');
  if (backHoldSeconds() <= 0) {
    closeBigBox();
    return;
  }
  AppState.backPressedAt = performance.now();
}
function releaseBigBoxBack() {
  if (!AppState.backPressedAt) return;
  const held = (performance.now() - AppState.backPressedAt) / 1000;
  AppState.backPressedAt = 0;
  if (held >= backHoldSeconds()) openBigBoxMenu();
  else closeBigBox();
}

    async function activateCurrentGame(game, trigger) {
      if (!game) return false;
      playThemeSound('select');
      if (game.steam_installable) {
        try {
          await api('/api/v2/game/store-action', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, action: 'install' }) });
          notify(t('notify.app.steam_install_queued'));
          return true;
        } catch (error) { notify(error.message); return false; }
      }
      if (game.gameyfin_id && !game.store_installed) {
        await installGameyfin(game);
        return true;
      }
      return Boolean(await launch(game, trigger || $('bigBoxPlay') || $('playButton')));
    }

    function bigBoxTypingActive() {
      const search = $('bigBoxHybridSearch');
      return search && !search.hidden && document.activeElement === search;
    }

    // S18: `#bigBox` is a <section role="dialog" aria-modal="true">, not a native
    // <dialog>, so it gets no modal behavior at all -- declaring aria-modal
    // without making the rest of the page inert is a lie the browser cannot
    // enforce. Tab walked straight into the topbar and the grid behind the
    // overlay. `inert` is the missing half: it removes the rest of the document
    // from the focus order, the accessibility tree and hit-testing in one
    // attribute.
    //
    // The keep-out list is explicit rather than "everything but #bigBox", because
    // the toast container is a top-layer popover that must stay reachable -- an
    // Undo button that vanishes because Big Box opened is B2's bug returning by
    // another route. `#gamepadHint` and `#errorBanner` are announced content
    // and must not be pulled out of the accessibility tree either.
    const INERT_KEEP_VISIBLE = new Set(['bigBox', 'toasts', 'toastLive', 'gamepadHint', 'errorBanner', 'lifecycle']);
    let inertedNodes = [];
    function setBackgroundInert(inert) {
      if (!inert) {
        for (const el of inertedNodes) {
          el.removeAttribute('inert');
          if (el.getAttribute('data-inert-by-bigbox') === '1') el.removeAttribute('aria-hidden');
        }
        inertedNodes = [];
        return;
      }
      inertedNodes = [];
      for (const el of document.body.children) {
        if (el.id && INERT_KEEP_VISIBLE.has(el.id)) continue;
        // Native modals and the un-ID'd wrappers that dialogs.js puts around
        // them manage their own modality; inerting the wrapper makes every
        // prompt (confirm/input/choice/trophy) dead (FE-07).
        if (el.tagName === 'DIALOG' || el.querySelector?.('dialog')) continue;
        if (el.contains($('bigBox'))) continue;
        el.setAttribute('inert', '');
        el.setAttribute('aria-hidden', 'true');
        el.setAttribute('data-inert-by-bigbox', '1');
        inertedNodes.push(el);
      }
    }

    // Releasing this is easy to forget, and a forgotten release is much worse than
    // the problem `inert` was added to solve. Any path that hides #bigBox
    // without going through closeBigBox() -- the empty-view branch, a deeplink,
    // the gamepad loop stopping on blur -- leaves the entire page unfocusable:
    // buttons render, clicks still fire, and `.focus()` is silently a no-op, so
    // every dialog's focus restore lands on <body> and keyboard navigation dies
    // for the rest of the session. So the release is *observed* rather than
    // called, the same way dialogs.js watches `dialog[open]`.
    function watchBigBoxVisibility() {
      const bigBox = $('bigBox');
      if (!bigBox) return;
      new MutationObserver(() => { if (bigBox.hidden) setBackgroundInert(false); })
        .observe(bigBox, { attributes: true, attributeFilter: ['hidden'] });
    }
    if ($('bigBox')) watchBigBoxVisibility();
    else document.addEventListener('DOMContentLoaded', watchBigBoxVisibility, { once: true });

    // FE-22: presses that belong to an overlay, to the screensaver, or to a
    // rotatable 3D model must not count as "tap the stage" -- clicking the pause
    // panel or dismissing the screensaver used to launch the carousel game
    // behind it, and a `.model-3d` drag moved the carousel instead of the model.
    const POINTER_IGNORED_SELECTOR = '#bigBoxContinue, #bigBoxPause, #bigBoxMenu, #partyOverlay, #bigBoxOsk, #screenSaver, #bigBoxStartupVideo, #bigBoxAchievementsDialog, .model-3d, [data-model]';
    function pointerPressIgnored(target) {
      if (!(target instanceof Element)) return true;
      return Boolean(target.closest(POINTER_IGNORED_SELECTOR));
    }
    function syncPointerNavigator() {
      const enabled = AppState.appSettings.pointer_nav_enabled !== false;
      const config = JSON.stringify({
        enabled,
        sensitivity: AppState.appSettings.spinner_sensitivity ?? 6,
        wheel: AppState.appSettings.mouse_wheel_nav !== false,
      });
      if (config === pointerNavigatorConfig) return;
      pointerNavigatorConfig = config;
      pointerNavigator?.destroy();
      pointerNavigator = null;
      if (!enabled || !$('bigBox')) return;
      pointerNavigator = createPointerNavigator({
        surface: $('bigBox'),
        sensitivity: AppState.appSettings.spinner_sensitivity ?? 6,
        wheelEnabled: AppState.appSettings.mouse_wheel_nav !== false,
        dragEnabled: true,
        isIgnored: pointerPressIgnored,
        onStep: (delta, source) => moveBigBox(delta, { wheel: source === 'wheel' }),
        onPage: delta => moveBigBox(delta * 10),
        onActivate: () => {
          const game = AppState.bigBoxGames[AppState.bigBoxIndex];
          if (game && $('bigBox') && !$('bigBox').hidden) activateCurrentGame(game);
        },
        onActivity: () => {
          AppState.bigBoxLastInput = performance.now();
          if (!$('screenSaver').hidden) stopScreenSaver();
        },
      });
    }
    function openBigBox() {
      AppState.bigBoxFilter = 'all';
      AppState.bigBoxSort = 'title';
      AppState.bigBoxHybridQuery = '';
      // The hybrid platform tab is reset with the other filters: a platform
      // remembered from an earlier open could match nothing now, and an empty
      // list sends openBigBox to the setup wizard instead of Big Box.
      AppState.bigBoxPlatform = 'all';
      // FE-127: the RetroAchievements filter is a filter too, and it was the one
      // remembered across opens -- a leftover "unmatched" hid every matched game
      // (and a leftover "matched" on a library with no RA ids hid everything, so
      // Big Box opened into the setup wizard). `#bigBoxRaFilter` reads
      // AppState in openBigBoxMenu(), so this is also what the menu shows.
      AppState.bigBoxRaFilter = 'all';
      AppState.bigBoxSearchMode = false;
      if ($('bigBoxHybridSearch')) $('bigBoxHybridSearch').value = '';
      AppState.games.forEach(item => { delete item._dnaWhy; });
      AppState.bigBoxGames = filteredBigBoxGames();
      if (!AppState.bigBoxGames.length) {
        // Keep Big Box hidden when there is nothing to show: a previous open
        // may have left it visible, but the empty view defers to the wizard.
        $('bigBox').hidden = true;
        notify('info', t('bigbox.empty_view_setup'));
        openSetupCenter();
        return;
      }
      AppState.bigBoxIndex = Math.max(0,AppState.bigBoxGames.findIndex(game => game.id === AppState.selectedId));
      AppState.bigBoxLastInput = performance.now();
      AppState.gamepadState = {};
      syncPointerNavigator();
      // Query battery once per BigBox open rather than per render frame.
      AppState.bigBoxBattery = null;
      readBattery().then(status => { AppState.bigBoxBattery = status; renderBigBox(); }).catch(() => {});
      $('bigBox').hidden = false;
      setBackgroundInert(true);
      const soundGen = ++themeSoundGen;
      configureThemeSounds(AppState.appSettings.theme, { enabled: AppState.appSettings.bigbox_sounds_enabled !== false })
        .then(() => startBigBoxThemeMusic(soundGen))
        .catch(() => {});
      $('bigBox').focus();
      const startup = $('bigBoxStartupVideo');
      if (startup && AppState.appSettings.bigbox_startup_video && !prefersReducedMotion()) {
        startup.src = apiPath(`/api/bigbox/startup-video?token=${encodeURIComponent(token)}`);
        startup.classList.remove('startup-video-done');
        startup.loop = AppState.appSettings.bigbox_startup_video_loop === true;
        startup.classList.toggle('startup-video-loop', startup.loop);
        startup.hidden = false;
        startup.play().catch(() => dismissStartupVideo());
      } else if (startup) {
        dismissStartupVideo();
        startup.removeAttribute('src');
      }
      renderBigBox();
      api('/api/bigbox/mode',{method:'POST',body:JSON.stringify({entering:true})}).catch(() => {});
      nativeFullscreen().catch(() => {});
      ensureGamepadLoop();
    }
    // FE-09: `ended` never fires for a looping video, a 404, a rejected
    // play(), or reduced motion, and the overlay covers the whole UI. Every
    // terminal path hides it, and any user input skips it immediately.
    function dismissStartupVideo() {
      const video = $('bigBoxStartupVideo');
      if (!video) return;
      video.classList.add('startup-video-done');
      video.classList.remove('startup-video-loop');
      video.pause();
      video.hidden = true;
    }

    async function closeBigBox() {
      stopScreenSaver();
      closeBigBoxContinue({ restoreFocus: false });
      // FE-25: Pause, Party, and the OSK are separate overlays that each register
      // a gamepad surface. Leaving them open kept them "active" after Big Box was
      // gone -- `bigBoxPauseOpen()` did not look at #bigBox at all -- so the pause
      // panel and the on-screen keyboard permanently swallowed desktop pad input.
      closeBigBoxPause();
      if (partyOverlayOpen()) closeParty();
      if (oskIsOpen()) closeOsk(false);
      // FE-20: nothing paused the background track on the way out, so library
      // music kept playing over the desktop. FE-77: retiring the ticket first means
      // an in-flight load cannot start it again after this line.
      themeSoundGen += 1;
      stopLibraryMusic();
      stopThemeMusic();
      syncGamepadLoop();
      $('bigBoxMenu').hidden = true;
      setBackgroundInert(false);
      // S30: the video snap loops forever after close and library music stays
      // pinned at 0.1 volume, so every later song in the session played at a
      // tenth of its intended level. `clearVideoSnap()` was simply never called
      // on the way out, while four render paths already called it on the way in.
      clearVideoSnap();
      if ($('bigBoxStartupVideo')) { $('bigBoxStartupVideo').pause(); $('bigBoxStartupVideo').hidden = true; }
      if ($('bigBoxBackdrop')) { $('bigBoxBackdrop').pause(); $('bigBoxBackdrop').hidden = true; $('bigBoxBackdrop').removeAttribute('src'); }
      // Shutdown applications are started by the server on the leaving edge.
      // Await that request (bounded to 3 s) so the window does not disappear
      // before the command launch has been accepted.
      try {
        await Promise.race([
          api('/api/bigbox/mode',{method:'POST',body:JSON.stringify({entering:false})}),
          new Promise(resolve => setTimeout(resolve, 3000)),
        ]);
      } catch (error) {
        notify(error.message);
      }
      $('bigBox').hidden = true;
      // FE-127: the desktop mood is restored *after* Big Box is hidden.
      // `applyMoodForGame()` reads `#bigBox.hidden` to decide whether the desktop
      // (or the Big Box stage) rules apply, so calling it one line earlier --
      // while Big Box was still visible -- took the Big Box branch and threw the
      // desktop palette away for good whenever `mood_match_bigbox` was off.
      const game = AppState.games.find(item => item.id === AppState.selectedId);
      applyMoodForGame(game).catch(() => {});
      if (document.fullscreenElement || nativeFullscreenOn) nativeFullscreen().catch(() => {});
    }
    function applyBigBoxDnaResults(payload) {
      const results = (payload && payload.results) || [];
      if (payload && payload.building) {
        if ($('bigBoxStatus')) $('bigBoxStatus').textContent = t('dna.building', { pct: 0 });
        AppState.bigBoxGames = [];
        AppState.bigBoxIndex = 0;
        renderBigBox();
        return;
      }
      const byId = new Map();
      AppState.games.forEach(item => {
        if (item.game_id != null) byId.set(String(item.game_id), item);
        byId.set(String(item.id), item);
      });
      const games = [];
      results.forEach(entry => {
        const game = byId.get(String(entry.game_id ?? ''));
        if (game) { game._dnaWhy = entry.why || []; games.push(game); }
      });
      // In smart mode an empty result set is a real answer ("no matches"),
      // not a reason to fall back to the title-filtered list.
      AppState.bigBoxGames = games;
      if (!games.length && $('bigBoxStatus')) $('bigBoxStatus').textContent = t('dna.no_results');
      AppState.bigBoxIndex = 0;
      renderBigBox();
    }
    // FE-16: `ignoreQuery` exists for the platform tab row. In DNA smart mode
    // `bigBoxHybridQuery` is a *semantic* query whose results come from the
    // server, so re-filtering by literal title text there emptied the tab row to
    // the one platform the current stage game happened to be on.
    function filteredBigBoxGames({ ignorePlatform = false, ignoreQuery = false } = {}) {
      const hiddenPlaylists = new Set(AppState.appSettings.bigbox_hidden_playlists || []);
      if (AppState.activePlaylist && hiddenPlaylists.has(AppState.activePlaylist)) AppState.activePlaylist = '';
      const hiddenPlatforms = new Set(AppState.appSettings.bigbox_hidden_platforms || []);
      const hiddenCategories = new Set(AppState.appSettings.bigbox_hidden_categories || []);
      let result = filteredGames().filter(game => !game.hide_in_bigbox && !hiddenPlatforms.has(game.platform || 'Unspecified') && !hiddenCategories.has(platformCategoryFor(game)));
      if (!ignorePlatform && AppState.bigBoxPlatform !== 'all') result = result.filter(game => (game.platform || 'Unspecified') === AppState.bigBoxPlatform);
      if (!ignoreQuery && AppState.bigBoxHybridQuery) {
        const query = AppState.bigBoxHybridQuery.toLowerCase();
        result = result.filter(game => [game.name,game.sort_title,game.genre,game.developer].join(' ').toLowerCase().includes(query));
      }
      if (AppState.bigBoxFilter === 'installed') result = result.filter(game => game.store_installed !== false && (game.path_exists || game.store_installed));
      if (AppState.bigBoxFilter === 'owned') result = result.filter(game => game.owned || game.store_catalog || game.gameyfin_id || game.steam_app_id || game.heroic_app_id || game.lutris_id);
      if (AppState.bigBoxFilter === 'favorites') result = result.filter(game => game.favorite);
      if (AppState.bigBoxFilter === 'playing') result = result.filter(game => ['Playing','Paused'].includes(game.progress));
      if (AppState.bigBoxFilter === 'completed') result = result.filter(game => ['Beaten','Completed','Mastered'].includes(game.progress));
      if (AppState.bigBoxRaFilter === 'matched') result = result.filter(game => game.ra_game_id);
      if (AppState.bigBoxRaFilter === 'unmatched') result = result.filter(game => !game.ra_game_id);
      result = [...result];
      if (AppState.bigBoxSort === 'rating') result.sort((a,b) => Number(b.rating || 0) - Number(a.rating || 0) || a.name.localeCompare(b.name));
      else if (AppState.bigBoxSort === 'recent') result.sort((a,b) => String(b.last_played || '').localeCompare(String(a.last_played || '')));
      else if (AppState.bigBoxSort === 'recent_activity') result.sort((a,b) => recentActivityValue(b) - recentActivityValue(a));
      else if (AppState.bigBoxSort === 'playtime') result.sort((a,b) => Number(b.playtime_seconds || 0) - Number(a.playtime_seconds || 0));
      else if (AppState.bigBoxSort === 'random') {
        for (let index = result.length - 1; index > 0; index--) {
          const swap = Math.floor(Math.random() * (index + 1));
          [result[index],result[swap]] = [result[swap],result[index]];
        }
      } else result.sort((a,b) => String(a.sort_title || a.name).localeCompare(String(b.sort_title || b.name)));
      return result;
    }
    function openBigBoxMenu() {
      ensureBigBoxHealthTile();
      syncBigBoxContinueVisibility();
      $('bigBoxFilter').value = AppState.bigBoxFilter;
      $('bigBoxSort').value = AppState.bigBoxSort;
      $('bigBoxRaFilter').value = AppState.bigBoxRaFilter;
      $('bigBoxMenu').hidden = false;
      consumeGamepadButtons();
      $('bigBoxFilter').focus();
    }
    function closeBigBoxMenu() {
      $('bigBoxMenu').hidden = true;
      consumeGamepadButtons();
      $('bigBox').focus();
      AppState.bigBoxLastInput = performance.now();
    }

    // ── Big Box Continue shelf (3.2 Work Package D) ─────────────────────────
    let bigBoxContinueActiveId = '';
    let bigBoxContinueReminderShown = false;
    let bigBoxContinueProbeController = null;
    let bigBoxContinueProbeGen = 0;

    function bigBoxContinueOpen() {
      const panel = $('bigBoxContinue');
      return Boolean(panel && !panel.hidden && $('bigBox') && !$('bigBox').hidden);
    }

    function abortBigBoxContinueProbe() {
      bigBoxContinueProbeGen += 1;
      bigBoxContinueProbeController?.abort();
      bigBoxContinueProbeController = null;
    }

    function syncBigBoxContinueVisibility() {
      const derived = getDerivedContinueShelf({ isBigBox: true });
      const populated = !derived.restricted && derived.items.length > 0;
      const menuBtn = $('bigBoxContinueMenuButton');
      const hint = $('bigBoxContinueHint');
      if (menuBtn) menuBtn.hidden = !populated;
      if (hint) hint.hidden = !populated;
      if (!populated && bigBoxContinueOpen()) closeBigBoxContinue({ restoreFocus: true });
      return derived;
    }

    function closeBigBoxContinue({ restoreFocus = true } = {}) {
      abortBigBoxContinueProbe();
      const panel = $('bigBoxContinue');
      if (panel) {
        panel.hidden = true;
        panel.innerHTML = '';
      }
      bigBoxContinueReminderShown = false;
      AppState.bigBoxLastInput = performance.now();
      consumeGamepadButtons();
      if (restoreFocus && $('bigBox') && !$('bigBox').hidden) {
        $('bigBox').focus();
      }
    }

    function openBigBoxContinue() {
      if (isRestrictedContext()) return;
      const derived = syncBigBoxContinueVisibility();
      if (!derived.items.length) return;
      if (!derived.items.some(it => it.gameId === bigBoxContinueActiveId)) {
        bigBoxContinueActiveId = derived.items[0].gameId;
      }
      bigBoxContinueReminderShown = false;
      const panel = $('bigBoxContinue');
      if (!panel) return;
      panel.hidden = false;
      AppState.bigBoxLastInput = performance.now();
      consumeGamepadButtons();
      renderBigBoxContinue();
      ensureGamepadLoop();
    }

    async function runBigBoxContinuePrimary(item, trigger) {
      const game = item?.game;
      if (!game) return;
      if (item.action === 'running') {
        closeBigBoxContinue({ restoreFocus: false });
        openBigBoxPause();
        return;
      }
      if (item.action === 'desktop_only') {
        notify(t('continue.manage_on_desktop'));
        return;
      }
      if (await activateCurrentGame(game, trigger)) {
        closeBigBoxContinue({ restoreFocus: true });
      }
    }

    function probeBigBoxContinueItem(item) {
      abortBigBoxContinueProbe();
      if (!item || !item.gameId || isRestrictedContext() || !bigBoxContinueOpen()) return;
      const expectedGameId = item.gameId;
      const gen = ++bigBoxContinueProbeGen;
      const controller = new AbortController();
      bigBoxContinueProbeController = controller;
      const shouldProbeResume = item.playable && !item.running;
      Promise.all([
        shouldProbeResume
          ? api(`/api/v2/resume/status?game_id=${encodeURIComponent(expectedGameId)}`, { signal: controller.signal }).catch(() => null)
          : Promise.resolve(null),
        item.momentId
          ? api(`/api/v2/moments?moment_id=${encodeURIComponent(item.momentId)}`, { signal: controller.signal }).catch(() => null)
          : Promise.resolve(null),
      ]).then(([resumeStatus, momentPayload]) => {
        if (controller.signal.aborted || gen !== bigBoxContinueProbeGen || bigBoxContinueActiveId !== expectedGameId) return;
        if (isRestrictedContext() || !bigBoxContinueOpen()) return;

        // Separate stable Resume checkpoint button (never mutates Play!)
        const resumeSlot = $('bigBoxContinueResumeSlot');
        if (resumeSlot) {
          resumeSlot.innerHTML = '';
          if (isResumeCheckpointReady(resumeStatus)) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.id = 'bigBoxContinueResumeBtn';
            btn.className = 'icon-button';
            const at = formatShortShelfDate(resumeStatus.state?.captured_at);
            btn.textContent = at ? t('continue.resume_checkpoint_at', { time: at }) : t('continue.resume_checkpoint');
            btn.onclick = async () => {
              if (await launchResumeCheckpoint(item.game, resumeStatus, btn)) {
                closeBigBoxContinue({ restoreFocus: true });
              }
            };
            resumeSlot.appendChild(btn);
          }
        }

        const momentItem = momentPayload?.item || null;
        // Approved Moment thumbnail only when available
        const thumbImg = $('bigBoxContinueThumb');
        if (momentItem && thumbImg instanceof HTMLImageElement) {
          // FE-74: a note-only bookmark stores `screenshot_index: null`, and
          // `Number(null)` is 0 -- the old guard therefore replaced the cover
          // with an unrelated screenshot[0] (or a 404).
          const sIdx = momentScreenshotIndex(momentItem);
          if (sIdx !== null) {
            const fallback = thumbImg.src;
            thumbImg.onerror = () => { thumbImg.onerror = null; thumbImg.src = fallback; };
            thumbImg.src = media(item.game, 'screenshot', sIdx);
          }
        }

        // On TV / Big Box, reveal bookmark text ONLY on explicit request!
        const reminderHost = $('bigBoxContinueReminderHost');
        if (reminderHost && momentItem?.note) {
          reminderHost.hidden = false;
          reminderHost.innerHTML = `<button type="button" class="icon-button" id="bigBoxContinueReminderToggle" aria-expanded="${bigBoxContinueReminderShown ? 'true' : 'false'}">${escapeHtml(bigBoxContinueReminderShown ? t('continue.hide_reminder') : t('continue.show_reminder'))}</button><p class="bigbox-continue-reminder" id="bigBoxContinueReminderText" ${bigBoxContinueReminderShown ? '' : 'hidden'}>${escapeHtml(momentItem.note)}</p>`;
          const toggle = $('bigBoxContinueReminderToggle');
          const textEl = $('bigBoxContinueReminderText');
          if (toggle && textEl) {
            toggle.onclick = () => {
              bigBoxContinueReminderShown = !bigBoxContinueReminderShown;
              toggle.setAttribute('aria-expanded', String(bigBoxContinueReminderShown));
              toggle.textContent = bigBoxContinueReminderShown ? t('continue.hide_reminder') : t('continue.show_reminder');
              textEl.hidden = !bigBoxContinueReminderShown;
            };
          }
        }

        // Separate stable Load bookmark button
        const bookmarkSlot = $('bigBoxContinueBookmarkSlot');
        if (bookmarkSlot) {
          bookmarkSlot.innerHTML = '';
          if (momentItem && isBookmarkSnapshotLoadable({ momentPayload, resumeStatus }) && !item.running) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.id = 'bigBoxContinueBookmarkBtn';
            btn.className = 'icon-button';
            const at = formatShortShelfDate(momentItem.resume_state?.captured_at || momentItem.created_at);
            btn.textContent = at ? t('continue.load_bookmark_at', { time: at }) : t('continue.load_bookmark');
            btn.onclick = async () => {
              if (await launchBookmarkSnapshot(item.game, momentItem, resumeStatus, btn)) {
                closeBigBoxContinue({ restoreFocus: true });
              }
            };
            bookmarkSlot.appendChild(btn);
          }
        }
      }).catch(() => {});
    }

    function renderBigBoxContinue() {
      const panel = $('bigBoxContinue');
      if (!panel || panel.hidden) return;
      const derived = getDerivedContinueShelf({ isBigBox: true });
      if (derived.restricted || !derived.items.length) {
        closeBigBoxContinue({ restoreFocus: true });
        return;
      }
      const items = derived.items;
      if (!items.some(it => it.gameId === bigBoxContinueActiveId)) {
        bigBoxContinueActiveId = items[0].gameId;
      }
      const activeIdx = Math.max(0, items.findIndex(it => it.gameId === bigBoxContinueActiveId));
      const active = items[activeIdx];
      const game = active.game;
      const sourceLabel = shelfSourceLabel(game);
      const dateText = isHistoryTrackingEnabled() && game.last_played ? formatShortShelfDate(game.last_played) : '';
      const meta = [game.platform || '', sourceLabel, dateText].filter(Boolean).join(' · ');
      const primaryLabel = active.action === 'running'
        ? t('continue.running_now')
        : active.action === 'install'
          ? t('continue.install')
          : active.action === 'desktop_only'
            ? t('continue.manage_on_desktop')
            : t('continue.play');

      panel.innerHTML = `<div class="bigbox-continue-panel">
        <div class="bigbox-continue-head">
          <h2>${escapeHtml(t('continue.title'))}</h2>
          <span class="bigbox-continue-pos">${escapeHtml(t('continue.position', { index: activeIdx + 1, total: items.length }))}</span>
          <button type="button" class="icon-button" id="bigBoxContinueClose">${escapeHtml(t('continue.bigbox_close'))}</button>
        </div>
        <div class="bigbox-continue-strip" role="list">${items.map(it => {
          const g = it.game;
          const isCur = it.gameId === active.gameId;
          return `<button type="button" class="bigbox-continue-card${isCur ? ' is-active' : ''}" data-bb-continue-id="${escapeHtml(it.gameId)}" aria-current="${isCur ? 'true' : 'false'}" role="listitem">
            ${g.has_cover ? `<img src="${coverSource(g)}" alt="" loading="lazy" decoding="async">` : `<span class="continue-tile-fallback">${escapeHtml(g.name || '')}</span>`}
            <span>${escapeHtml(g.name || '')}</span>
          </button>`;
        }).join('')}</div>
        <div class="bigbox-continue-stage">
          <div class="bigbox-continue-cover">${game.has_cover ? `<img id="bigBoxContinueThumb" src="${coverSource(game)}" alt="">` : `<div class="cover-title">${escapeHtml(game.name || '')}</div>`}</div>
          <div class="bigbox-continue-copy">
            <div class="hero-kicker">${escapeHtml(meta)}${active.pinned ? ` · ${escapeHtml(t('continue.pinned'))}` : ''}</div>
            <h3>${escapeHtml(game.name || '')}</h3>
            ${active.momentMissing ? `<p class="continue-notice">${escapeHtml(t('continue.bookmark_unavailable'))}</p>` : ''}
            <div id="bigBoxContinueReminderHost" hidden></div>
            <div class="bigbox-continue-actions">
              <button type="button" class="${active.action === 'play' ? 'bigbox-play' : 'icon-button'}" id="bigBoxContinuePlay" ${active.action === 'desktop_only' ? 'disabled' : ''}>${escapeHtml(primaryLabel)}</button>
              <span id="bigBoxContinueResumeSlot" class="continue-action-slot"></span>
              <span id="bigBoxContinueBookmarkSlot" class="continue-action-slot"></span>
            </div>
          </div>
        </div>
      </div>`;

      $('bigBoxContinueClose').onclick = () => closeBigBoxContinue({ restoreFocus: true });
      $('bigBoxContinuePlay').onclick = () => runBigBoxContinuePrimary(active, $('bigBoxContinuePlay'));
      panel.querySelectorAll('[data-bb-continue-id]').forEach(btn => {
        btn.onclick = () => {
          const gid = btn.dataset.bbContinueId;
          if (!gid || gid === bigBoxContinueActiveId) return;
          bigBoxContinueActiveId = gid;
          bigBoxContinueReminderShown = false;
          renderBigBoxContinue();
        };
      });
      const focusTarget = $('bigBoxContinuePlay')?.disabled ? $('bigBoxContinueClose') : $('bigBoxContinuePlay');
      focusTarget?.focus();
      probeBigBoxContinueItem(active);
    }

    function handleBigBoxContinueGamepad(edge) {
      const panel = $('bigBoxContinue');
      const derived = getDerivedContinueShelf({ isBigBox: true });
      const items = derived.items;

      if (edge('back')) {
        closeBigBoxContinue({ restoreFocus: true });
        return;
      }
      if ((edge('left') || edge('right')) && items.length > 1) {
        const curIdx = Math.max(0, items.findIndex(it => it.gameId === bigBoxContinueActiveId));
        const delta = edge('left') ? -1 : 1;
        bigBoxContinueActiveId = items[(curIdx + delta + items.length) % items.length].gameId;
        bigBoxContinueReminderShown = false;
        playThemeSound('move');
        renderBigBoxContinue();
      } else if (edge('up') || edge('down')) {
        const buttons = [...(panel?.querySelectorAll('.bigbox-continue-actions button:not([disabled]), #bigBoxContinueReminderToggle, #bigBoxContinueClose') || [])]
          .filter(el => !el.closest('[hidden]'));
        if (buttons.length) {
          let idx = buttons.indexOf(document.activeElement);
          const delta = edge('up') ? -1 : 1;
          idx = idx < 0 ? 0 : (idx + delta + buttons.length) % buttons.length;
          buttons[idx].focus();
        }
      } else if (edge('play')) {
        const focused = document.activeElement?.closest?.('#bigBoxContinue button:not([disabled])');
        const target = focused || $('bigBoxContinuePlay');
        if (target && !target.disabled) {
          playThemeSound('select');
          consumeGamepadButtons();
          target.click();
        }
      }
    }
    // ── Library health tile (Flagship 8, H5) ───────────────────────────────
    // Read-only on the couch: cached score + worst dimension, controller-
    // navigable breakdown, and a "Re-scan library" action. No fix flows here.
    const HEALTH_DIMENSIONS = ['file_integrity', 'duplicates', 'artwork', 'metadata', 'launch_readiness'];
    function ensureBigBoxHealthTile() {
      const panel = document.querySelector('#bigBoxMenu .bigbox-menu-panel .dialog-actions');
      if (!panel || panel.querySelector('#bigBoxHealthButton')) return;
      const button = document.createElement('button');
      button.type = 'button';
      button.id = 'bigBoxHealthButton';
      button.className = 'icon-button';
      button.dataset.i18n = 'health.open';
      button.textContent = t('health.open');
      button.onclick = () => { closeBigBoxMenu(); openBigBoxHealth(); };
      panel.appendChild(button);
    }
    function healthTileDialog() {
      let dialog = $('bigBoxHealthDialog');
      if (dialog) return dialog;
      dialog = document.createElement('dialog');
      dialog.id = 'bigBoxHealthDialog';
      dialog.setAttribute('aria-modal', 'true');
      dialog.innerHTML = `<div class="dialog-head"><h2 data-i18n="health.title">${escapeHtml(t('health.title'))}</h2><button type="button" class="icon-button" data-health-close aria-label="${escapeHtml(t('health.dismiss'))}">×</button></div><div class="dialog-body" data-health-body><p class="description">${escapeHtml(t('common.loading'))}</p></div><div class="dialog-actions"><button type="button" class="primary" data-health-rescan>${escapeHtml(t('health.rescan'))}</button><button type="button" class="icon-button" data-health-close>${escapeHtml(t('health.dismiss'))}</button></div>`;
      document.body.appendChild(dialog);
      dialog.querySelectorAll('[data-health-close]').forEach(button => button.onclick = () => { dialog.close(); $('bigBox')?.focus(); });
      dialog.querySelector('[data-health-rescan]').onclick = async () => {
        try {
          await api('/api/v2/library/health/scan', { method: 'POST', body: '{}' });
          notify(t('health.scan_queued'));
        } catch (error) { notify(error.message); }
      };
      return dialog;
    }
    async function openBigBoxHealth() {
      const dialog = healthTileDialog();
      const body = dialog.querySelector('[data-health-body]');
      if (!dialog.open) dialog.showModal();
      try {
        const snapshot = await api('/api/v2/library/health');
        if (!snapshot.scanned) {
          body.innerHTML = `<p class="description">${escapeHtml(t('health.no_scan'))}</p>`;
        } else {
        const dims = snapshot.dimensions || {};
        const worst = HEALTH_DIMENSIONS.reduce((acc, dim) => (!acc || (dims[dim]?.score ?? 100) < (dims[acc]?.score ?? 100) ? dim : acc), null);
        body.innerHTML = `<div class="health-hero">
          <div class="health-score ${snapshot.score >= 85 ? 'health-great' : snapshot.score >= 60 ? 'health-ok' : 'health-poor'}">${snapshot.score}</div>
          <div class="health-hero-meta"><div class="description">${escapeHtml(t('health.computed', { count: snapshot.game_count }))}</div>
          ${worst ? `<div class="description">${escapeHtml(t('health.weakest', { dimension: t(`health.dim_${worst}`, worst) }))}</div>` : ''}</div>
        </div>
        <div class="health-dims">${HEALTH_DIMENSIONS.map(dim => {
          const sub = dims[dim]?.score ?? 0;
          return `<div class="health-dim"><span class="health-dim-name">${escapeHtml(t(`health.dim_${dim}`, dim))}</span><span class="health-bar"><span class="health-bar-fill" style="width:${sub}%"></span></span><span class="health-dim-score">${sub}</span></div>`;
        }).join('')}</div>`;
        }
      } catch (error) {
        body.innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
      }
      dialog.querySelector('[data-health-rescan]')?.focus();
    }
    function applyBigBoxMenu() {
      const currentId = AppState.bigBoxGames[AppState.bigBoxIndex]?.id;
      // FE-75: the new filters are applied and evaluated before anything is
      // committed. Committing first left `AppState.bigBoxGames` empty when the
      // combination matched nothing, and the panel stayed open on a frozen Big Box.
      const previous = {
        filter: AppState.bigBoxFilter,
        sort: AppState.bigBoxSort,
        raFilter: AppState.bigBoxRaFilter,
      };
      AppState.bigBoxFilter = $('bigBoxFilter').value;
      AppState.bigBoxSort = $('bigBoxSort').value;
      AppState.bigBoxRaFilter = $('bigBoxRaFilter').value;
      const quickPreset = $('bigBoxQuickPreset')?.value;
      if (quickPreset) {
        const preset = AppState.filterPresets.find(item => item.name === quickPreset);
        if (preset?.rules) {
          AppState.bigBoxFilter = preset.rules.view === 'favorites' ? 'favorites' : preset.rules.view === 'installed' ? 'installed' : preset.rules.view === 'owned' ? 'owned' : preset.rules.view === 'playing' ? 'playing' : preset.rules.view === 'completed' ? 'completed' : AppState.bigBoxFilter;
        }
      }
      const matching = filteredBigBoxGames();
      if (!matching.length) {
        AppState.bigBoxFilter = previous.filter;
        AppState.bigBoxSort = previous.sort;
        AppState.bigBoxRaFilter = previous.raFilter;
        notify(t('notify.bigbox.no_matches'));
        return;
      }
      AppState.bigBoxGames = matching;
      AppState.bigBoxIndex = Math.max(0,AppState.bigBoxGames.findIndex(game => game.id === currentId));
      closeBigBoxMenu();
      renderBigBox();
    }
    function coverflowWindow(items, active, radius = 5) {
      if (items.length <= radius * 2 + 1) return items.map((item, index) => ({ item, index }));
      const window = [];
      for (let offset = -radius; offset <= radius; offset++) {
        const index = (active + offset + items.length) % items.length;
        window.push({ item: items[index], index, offset });
      }
      return window;
    }
    function moveBigBox(change, { wheel = false } = {}) {
      if (wheel && !wheelStepAllowed(performance.now(), AppState.bigBoxLastMove || 0, AppState.appSettings.bigbox_wheel_speed)) return;
      AppState.bigBoxLastMove = performance.now();
      // S32: a filter that matches nothing left the list empty, the modulo went
      // to NaN, and `bigBoxGames[NaN].id` threw -- every frame, from the gamepad
      // tick, where the error is swallowed and the stage simply stops advancing.
      // A zero-length list has no next card, so the only correct answer is to do
      // nothing and let the already-rendered empty view stand.
      const count = AppState.bigBoxGames.length;
      if (!count) return;
      AppState.bigBoxIndex = (AppState.bigBoxIndex + change % count + count) % count;
      const game = AppState.bigBoxGames[AppState.bigBoxIndex];
      if (!game) return;
      AppState.selectedId = game.id;
      AppState.bigBoxLastInput = performance.now();
      playThemeSound('move');
      renderBigBox();
      // The stage is rebuilt on every step, so slide the new content in from the direction of travel
      // (ADR 0063). Durations are tokens, so reduced motion makes this instant.
      const stage = $('bigBoxStage');
      if (stage && change) {
        stage.classList.remove('nav-next', 'nav-prev');
        void stage.offsetWidth;
        stage.classList.add(change > 0 ? 'nav-next' : 'nav-prev');
      }
    }

    // --- Video snap player (1.9.0) ---
    // ponytail: single reused <video> element, 600ms debounce, ducks BGM,
    // respects prefers-reduced-motion, falls back to static cover.
    let _videoSnapEl = null;
    let _videoSnapControls = null;
    let _videoSnapTimer = 0;
    let _videoSnapGameId = null;
    const _reducedMotion = () => prefersReducedMotion();

    function videoVolume() {
      const value = Number(AppState.appSettings.bigbox_video_volume);
      return Number.isFinite(value) ? Math.min(1, Math.max(0, value)) : 0.8;
    }

    function mountVideoControls(video) {
      if (AppState.appSettings.bigbox_video_controls === false) return null;
      const cover = video.closest('.bigbox-cover');
      if (!cover) return null;
      const bar = document.createElement('div');
      bar.className = 'bigbox-video-controls';
      bar.setAttribute('role', 'group');
      bar.setAttribute('aria-label', 'Video controls');
      bar.innerHTML = '<button type="button" data-video-toggle aria-label="Pause video">Pause</button><input type="range" min="0" max="1000" value="0" aria-label="Seek video"><button type="button" data-video-mute aria-label="Mute video">Mute</button><button type="button" data-video-fullscreen aria-label="Full screen video">Full screen</button>';
      cover.appendChild(bar);
      const toggle = bar.querySelector('[data-video-toggle]');
      const seek = bar.querySelector('input[type="range"]');
      const mute = bar.querySelector('[data-video-mute]');
      const full = bar.querySelector('[data-video-fullscreen]');
      let hideTimer = 0;
      const show = () => {
        bar.classList.add('is-active');
        if (hideTimer) clearTimeout(hideTimer);
        scheduleHide();
      };
      const scheduleHide = () => {
        if (hideTimer) clearTimeout(hideTimer);
        hideTimer = setTimeout(() => { bar.classList.remove('is-active'); hideTimer = 0; }, 2000);
      };
      cover.addEventListener('pointerenter', show);
      cover.addEventListener('pointermove', show);
      cover.addEventListener('pointerleave', scheduleHide);
      bar.addEventListener('focusin', show);
      bar.addEventListener('focusout', event => {
        if (!bar.contains(event.relatedTarget)) scheduleHide();
      });
      const sync = () => {
        toggle.textContent = video.paused ? 'Play' : 'Pause';
        toggle.setAttribute('aria-label', video.paused ? 'Play video' : 'Pause video');
        mute.textContent = video.muted ? 'Unmute' : 'Mute';
        mute.setAttribute('aria-label', video.muted ? 'Unmute video' : 'Mute video');
        if (seek && Number.isFinite(video.duration) && video.duration > 0) {
          seek.value = String(Math.round(video.currentTime / video.duration * 1000));
        }
      };
      toggle.onclick = event => { event.stopPropagation(); if (video.paused) video.play().catch(() => {}); else video.pause(); sync(); };
      mute.onclick = event => { event.stopPropagation(); video.muted = !video.muted; sync(); };
      seek.oninput = event => {
        event.stopPropagation();
        if (Number.isFinite(video.duration) && video.duration > 0) video.currentTime = Number(seek.value) / 1000 * video.duration;
      };
      full.onclick = event => { event.stopPropagation(); video.requestFullscreen?.().catch(() => notify(t('notify.app.bigbox_fullscreen_unavailable'))); };
      video.addEventListener('play', sync);
      video.addEventListener('pause', sync);
      video.addEventListener('timeupdate', sync);
      sync();
      // FE-76: one teardown per bar. Re-rendering the same game re-attached the
      // video and mounted a second bar -- two listener sets on one element and an
      // orphaned bar whose hide timer kept firing after it left the DOM.
      bar._cleanup = () => {
        if (hideTimer) { clearTimeout(hideTimer); hideTimer = 0; }
        video.removeEventListener('play', sync);
        video.removeEventListener('pause', sync);
        video.removeEventListener('timeupdate', sync);
        cover.removeEventListener('pointerenter', show);
        cover.removeEventListener('pointermove', show);
        cover.removeEventListener('pointerleave', scheduleHide);
        bar.remove();
      };
      return bar;
    }

    function clearVideoSnap() {
      if (_videoSnapTimer) { clearTimeout(_videoSnapTimer); _videoSnapTimer = 0; }
      if (_videoSnapEl) { _videoSnapEl.pause(); _videoSnapEl.removeAttribute('src'); _videoSnapEl.load(); _videoSnapEl = null; }
      // FE-76: tear the bar down through its own cleanup so the video listeners and
      // the hide timer go with it.
      _videoSnapControls?._cleanup?.();
      _videoSnapControls?.remove();
      _videoSnapControls = null;
      _videoSnapGameId = null;
      if (AppState.libraryBgm && AppState.libraryBgm.volume < 0.4) {
        AppState.libraryBgm.volume = AppState.appSettings.video_bgm_mix ? 0.35 : 0.6;
      }
    }

    function scheduleVideoSnap(game) {
      if (_reducedMotion()) return;
      if (_videoSnapTimer) clearTimeout(_videoSnapTimer);
      // media() always builds a URL; gate on the has_video flag so games
      // without a snap never get a doomed <video> element.
      if (!game.has_video) { clearVideoSnap(); return; }
      const videoUrl = media(game, 'video');
      _videoSnapTimer = setTimeout(() => {
        _videoSnapTimer = 0;
        const coverEl = document.querySelector('.bigbox-cover');
        if (!coverEl) return;
        if (_videoSnapGameId === game.id && _videoSnapEl) {
          if (!_videoSnapEl.isConnected) {
            coverEl.appendChild(_videoSnapEl);
            // FE-76: the previous bar belongs to a cover that no longer exists.
            _videoSnapControls?._cleanup?.();
            _videoSnapControls = null;
            _videoSnapControls = mountVideoControls(_videoSnapEl);
            // ...and re-attaching must resume the snap instead of leaving a still
            // frame until the user touches the controls.
            _videoSnapEl.play?.().catch(() => {});
          }
          return;
        }
        clearVideoSnap();
        const el = document.createElement('video');
        el.muted = !AppState.appSettings.video_bgm_mix;
        el.loop = true;
        el.playsInline = true;
        el.volume = videoVolume();
        el.className = 'bigbox-video-snap';
        el.src = videoUrl;
        coverEl.appendChild(el);
        _videoSnapEl = el;
        _videoSnapGameId = game.id;
        _videoSnapControls = mountVideoControls(el);
        const start = () => el.play().catch(() => {
          // Autoplay policy: retry muted once, then leave the static cover.
          el.muted = true;
          el.play().catch(() => {});
          if (!AppState.appSettings.video_bgm_mix) return;
          notify(t('notify.app.video_audio_click'));
        });
        start();
        // Duck BGM while video plays
        if (AppState.libraryBgm && AppState.appSettings.video_bgm_mix) AppState.libraryBgm.volume = 0.1;
      }, 600);
    }

    function syncBigBoxBackdrop(game) {
      const backdrop = $('bigBoxBackdrop');
      if (!backdrop) return;
      const platformPath = AppState.appSettings.platform_videos?.[game?.platform || ''];
      const enabled = AppState.appSettings.bigbox_video_backdrop === true;
      const source = enabled ? (platformPath ? apiPath(`/api/platform/video?platform=${encodeURIComponent(game.platform)}&token=${encodeURIComponent(token)}`) : (game?.has_video ? media(game, 'video') : '')) : '';
      if (!source) {
        backdrop.hidden = true;
        backdrop.pause();
        backdrop.removeAttribute('src');
        return;
      }
      if (backdrop.getAttribute('src') !== source) backdrop.src = source;
      backdrop.hidden = false;
      backdrop.play().catch(() => {});
    }
    // --- end video snap ---
    function renderBigBox() {
      const game = AppState.bigBoxGames[AppState.bigBoxIndex];
      syncBigBoxContinueVisibility();
      applyMoodForGame(game).catch(() => {});
      syncBigBoxBackdrop(game);
      if (!game) {
        // An empty list (a search or smart search with no matches) used to
        // leave the previous game on stage with its Play button still bound
        // to that game, so clicking Play launched a game that was not a match.
        clearVideoSnap();
        if ($('bigBoxStage')) $('bigBoxStage').innerHTML = '';
        return;
      }
      const hint = AppState.appSettings.controller_prompt_hint || 'A Play · B Back · M Menu';
      const battery = $('bigBoxBattery');
      if (battery) {
        const label = AppState.appSettings.battery_indicator === false ? '' : batteryLabel(AppState.bigBoxBattery);
        battery.hidden = !label;
        battery.textContent = label;
        battery.setAttribute('aria-label', label ? `Battery ${label}` : '');
      }
      if ($('bigBoxStatus')) {
        $('bigBoxStatus').textContent = hint;
      }
      const mode = AppState.appSettings.bigbox_mode || 'stage';
      if ($('bigBoxHybridSearch')) $('bigBoxHybridSearch').hidden = mode !== 'hybrid';
      if ($('bigBoxDnaToggle')) { $('bigBoxDnaToggle').hidden = mode !== 'hybrid'; setDnaSearchMode(dnaSearchMode(), { search: false }); }
      const playLabel = game.steam_installable
        ? '⬇ INSTALL'
        : game.gameyfin_id && !game.store_installed
          ? '⬇ INSTALL'
          : (AppState.appSettings.dynamic_play_button === false ? '▶ PLAY' : (game.versions || []).length ? '▶ PLAY DEFAULT' : (game.applications || []).length ? '▶ PLAY GAME' : '▶ PLAY');
      const steamRepairBtn = game.steam_repairable
        ? '<button class="icon-button" id="bigBoxSteamRepair" style="margin-left:var(--space-sm)">Verify Steam files</button>'
        : '';
      if (mode === 'hybrid') {
        clearVideoSnap();
        // The tab row lists every platform, not just the ones left after the
        // platform filter -- built from bigBoxGames it collapsed to the one
        // selected tab after the first click, with no way to switch back.
        const platforms = [...new Set(filteredBigBoxGames({ ignorePlatform: true, ignoreQuery: dnaSearchMode() === 'smart' }).map(item => item.platform || 'Unspecified'))].sort();
        if (AppState.bigBoxPlatform === 'all' && platforms.length) {
          // Narrow the list to the chosen tab too; navigating an unfiltered
          // list off this platform snapped straight back to its first game.
          AppState.bigBoxPlatform = platforms.includes(game.platform || 'Unspecified') ? (game.platform || 'Unspecified') : platforms[0];
          if (!(dnaSearchMode() === 'smart' && AppState.bigBoxHybridQuery)) {
            AppState.bigBoxGames = filteredBigBoxGames();
            AppState.bigBoxIndex = Math.max(0, AppState.bigBoxGames.findIndex(item => item.id === game.id));
            return renderBigBox();
          }
        }
        const platformGames = AppState.bigBoxGames.filter(item => (item.platform || 'Unspecified') === AppState.bigBoxPlatform);
        if (platformGames.length && !platformGames.some(item => item.id === game.id)) {
          AppState.bigBoxIndex = AppState.bigBoxGames.findIndex(item => item.id === platformGames[0].id);
          return renderBigBox();
        }
        $('bigBoxStage').className = 'bigbox-stage bigbox-hybrid';
        const canAct = (game.path_exists && game.store_installed !== false) || (game.gameyfin_id && !game.store_installed) || game.steam_installable;
        const ownedLabel = game.gameyfin_id ? ` · ${game.store_installed ? 'Installed' : 'Owned'}` : '';
        const uninstallBtn = game.gameyfin_id && game.store_installed ? '<button class="icon-button" id="bigBoxUninstall" style="margin-left:var(--space-sm)">Uninstall</button>' : '';
        $('bigBoxStage').innerHTML = `<div class="bigbox-platforms">${platforms.map(name => `<button class="bigbox-platform ${AppState.bigBoxPlatform === name ? 'active' : ''}" data-bigbox-platform="${escapeHtml(name)}">${escapeHtml(name)}</button>`).join('')}</div><div class="bigbox-copy"><div class="hero-kicker">${escapeHtml(game.platform || '')}${ownedLabel}</div><h2>${escapeHtml(game.name)}</h2><p>${escapeHtml(game.description || [game.genre,game.developer].filter(Boolean).join(' · '))}</p>${game._dnaWhy && game._dnaWhy.length ? `<p class="bigbox-dna-why">${game._dnaWhy.map(chip => `<span class="dna-chip">${escapeHtml(chip)}</span>`).join('')}</p>` : ''}<button class="bigbox-play" id="bigBoxPlay" ${canAct ? '' : 'disabled'}>${playLabel}</button>${steamRepairBtn}${uninstallBtn}<button class="icon-button" id="bigBoxDnaSimilar" style="margin-left:var(--space-sm)">${escapeHtml(t('dna.more_like_this'))}</button></div>`;
        document.querySelectorAll('[data-bigbox-platform]').forEach(button => button.onclick = () => {
          AppState.bigBoxPlatform = button.dataset.bigboxPlatform;
          // In smart mode with a query, re-run smart search (platform goes
          // to the DNA filters) instead of dropping to title filtering.
          if (dnaSearchMode() === 'smart' && AppState.bigBoxHybridQuery) {
            $('bigBoxHybridSearch')?.dispatchEvent(new Event('input', { bubbles: true }));
            return;
          }
          AppState.bigBoxGames = filteredBigBoxGames();
          AppState.bigBoxIndex = 0;
          renderBigBox();
        });
      } else if (mode === 'coverflow') {
        clearVideoSnap();
        $('bigBoxStage').className = 'bigbox-stage';
        const canAct = (game.path_exists && game.store_installed !== false) || (game.gameyfin_id && !game.store_installed) || game.steam_installable;
        const ownedLabel = game.gameyfin_id ? ` · ${game.store_installed ? 'Installed' : 'Owned'}` : '';
        const uninstallBtn = game.gameyfin_id && game.store_installed ? '<button class="icon-button" id="bigBoxUninstall" style="margin-left:var(--space-sm)">Uninstall</button>' : '';
        const cards = coverflowWindow(AppState.bigBoxGames, AppState.bigBoxIndex);
        $('bigBoxStage').innerHTML = `<div class="coverflow-strip" data-coverflow-strip>${cards.map(({item,index,offset = 0}) => `<button class="coverflow-card ${index === AppState.bigBoxIndex ? 'active' : 'jewel-case'}" data-coverflow="${index}" style="--coverflow-offset:${offset}" aria-label="Open ${escapeHtml(item.name)}">${index === AppState.bigBoxIndex ? renderCoverModel(item, { tools: false }) : `<img${item.has_cover ? '' : ' class="cover-placeholder"'} src="${coverSource(item)}" alt="" loading="lazy" decoding="async">`}</button>`).join('')}</div><div class="bigbox-copy"><div class="hero-kicker">${escapeHtml(game.platform || '')}${ownedLabel}</div><h2>${escapeHtml(game.name)}</h2><p>${escapeHtml(game.description || [game.genre,game.developer].filter(Boolean).join(' · '))}</p><button class="bigbox-play" id="bigBoxPlay" ${canAct ? '' : 'disabled'}>${playLabel}</button>${steamRepairBtn}${uninstallBtn}</div>`;
        document.querySelector('[data-coverflow-strip]')?.addEventListener('click', event => {
          const button = event.target.closest('[data-coverflow]');
          if (!button) return;
          const index = Number(button.dataset.coverflow);
          // FE-86: re-rendering the card the user is already on rebuilt the 3D
          // cover from scratch, so a rotated model snapped back to 0° the moment
          // it was clicked (and a rotation drag ends with exactly that click).
          if (index === AppState.bigBoxIndex) return;
          AppState.bigBoxIndex = index;
          AppState.selectedId = AppState.bigBoxGames[AppState.bigBoxIndex].id;
          renderBigBox();
        });
        bindCoverModel($('bigBoxStage'));
      } else {
        $('bigBoxStage').className = 'bigbox-stage';
        const model = coverModelFor(game) !== 'none' ? renderCoverModel(game) : '';
        $('bigBoxStage').innerHTML = `<div class="bigbox-cover${game.has_cover ? '' : ' no-image'}">${model || `<img${game.has_cover ? '' : ' class="cover-placeholder"'} src="${coverSource(game)}" alt="">`}</div><div class="bigbox-copy"><div class="hero-kicker">${escapeHtml(game.platform || '')}${game.gameyfin_id ? ` · ${game.store_installed ? 'Installed' : 'Owned'}` : ''}</div><h2>${escapeHtml(game.name)}</h2><p>${escapeHtml(game.description || [game.genre,game.developer].filter(Boolean).join(' · '))}</p><button class="bigbox-play" id="bigBoxPlay" ${(game.path_exists && game.store_installed !== false) || (game.gameyfin_id && !game.store_installed) || game.steam_installable ? '' : 'disabled'}>${playLabel}</button>${steamRepairBtn}${game.gameyfin_id && game.store_installed ? '<button class="icon-button" id="bigBoxUninstall" style="margin-left:var(--space-sm)">Uninstall</button>' : ''}</div>`;
        bindCoverModel($('bigBoxStage'));
        scheduleVideoSnap(game);
      }
      $('bigBoxPlay').onclick = () => activateCurrentGame(game);
      if ($('bigBoxDnaSimilar')) $('bigBoxDnaSimilar').onclick = () => dnaMoreLikeThisBigBox(game.name);
      if ($('bigBoxSteamRepair')) $('bigBoxSteamRepair').onclick = async () => {
        try {
          await api('/api/game/store-action', { method: 'POST', body: JSON.stringify({ id: game.id, game_id: game.game_id, action: 'repair' }) });
          notify(t('notify.app.steam_verify_queued'));
        } catch (error) { notify(error.message); }
      };
      if ($('bigBoxUninstall')) $('bigBoxUninstall').onclick = () => uninstallGameyfin(game);
      applyLibraryMusic();
    }
    function libraryMusicSource() {
      // FE-20: `library_music` is a path on the server's filesystem. Assigning it
      // straight to Audio.src asked the *page origin* for e.g. `/home/me/music.mp3`,
      // which no route serves, so background music was always a 404. The route
      // below streams the approved file and needs the session token.
      if (!AppState.appSettings.library_music) return '';
      return apiPath(`/api/v2/bigbox/music?token=${encodeURIComponent(token)}`);
    }
    function stopLibraryMusic() {
      if (!AppState.libraryBgm) return;
      AppState.libraryBgm.pause();
    }
    function applyLibraryMusic() {
      const source = libraryMusicSource();
      if (!source) { if (AppState.libraryBgm) { AppState.libraryBgm.pause(); AppState.libraryBgm = null; } return; }
      if (!AppState.libraryBgm) { AppState.libraryBgm = new Audio(); AppState.libraryBgm.loop = true; AppState.libraryBgm.volume = AppState.appSettings.video_bgm_mix ? 0.35 : 0.6; }
      if (AppState.libraryBgm.getAttribute('src') !== source) { AppState.libraryBgm.pause(); AppState.libraryBgm.src = source; }
      if ($('bigBox').hidden) { AppState.libraryBgm.pause(); return; }
      AppState.libraryBgm.play().catch(() => {});
    }
    function closeBigBoxPause() {
      const panel = $('bigBoxPause');
      // FE-71: the panel is a sibling of #bigBox, so hiding it while it owns focus
      // dropped focus to <body> and the stage stopped answering the pad/keys. One
      // shared close keeps the restore, whether Escape, a backdrop press, or an
      // action button got here.
      const hadFocus = Boolean(panel && panel.contains(document.activeElement));
      panel.hidden = true;
      if (hadFocus && $('bigBox') && !$('bigBox').hidden) $('bigBox').focus();
      AppState.bigBoxLastInput = performance.now();
    }
    // FE-26: one reader for the session list, shared by the pause panel's
    // controls, so a Pause/Resume/Exit is always followed by the server's own
    // answer instead of the pre-action copy of AppState.runningGames.
    async function refreshRunningGames() {
      try {
        const result = await api(`/api/running?after=${AppState.lastSessionEvent}`);
        AppState.runningGames = result.running || [];
        AppState.lastSessionEvent = result.last_event ?? AppState.lastSessionEvent;
      } catch { /* keep the last known list; the panel reopens with it */ }
    }
    function bigBoxPauseOpen() {
      const panel = $('bigBoxPause');
      return Boolean(panel && !panel.hidden && $('bigBox') && !$('bigBox').hidden);
    }
    function openBigBoxPause() {
      const session = AppState.runningGames[0];
      if (!session) return openSessions();
      const game = gameForSession(session);
      $('bigBoxPauseTitle').textContent = session.game;
      $('bigBoxPauseMeta').textContent = `${session.paused ? 'Paused' : 'Running'} · started ${String(session.started || '').replace('T',' ')}`;
      const achievementSources = Object.keys(game?.achievement_sources || {}).length;
      const highscoreGame = Boolean(game && (game.platform === 'Arcade' || game.rom_name));
      $('bigBoxPauseActions').innerHTML = `<button class="primary" data-pause-action="${session.launch_id}:${session.paused ? 'resume' : 'pause'}">${session.paused ? 'Resume' : 'Pause'}</button><button class="icon-button" data-pause-action="${session.launch_id}:stop">Exit game</button>${game ? '<button class="icon-button" id="pauseMoment">Capture moment</button><button class="icon-button" id="pauseClip">Clip it</button>' : ''}${(game?.documents || []).map((item,index) => `<button class="icon-button" data-pause-doc="${game.id}:${index}">Read ${escapeHtml(item.name)}</button>`).join('') || ''}${AppState.raConfigured || achievementSources ? `<button class="icon-button" id="pauseAchievements">Achievements</button>` : ''}${highscoreGame ? '<button class="icon-button" id="pauseHighscores">High scores</button><button class="icon-button" id="pauseExportHighscores">Export high scores</button><button class="icon-button" id="pauseImportHighscores">Import high scores</button>' : ''}`;
      $('bigBoxPauseHighscores').textContent = '';
      document.querySelectorAll('[data-pause-action]').forEach(button => button.onclick = async () => {
        // FE-26: `launch_id` is server-generated and not guaranteed free of ':',
        // so splitting on the *first* colon truncated it and the control request
        // went to a session that does not exist.
        const raw = String(button.dataset.pauseAction || '');
        const split = raw.lastIndexOf(':');
        if (split <= 0) return;
        const launch_id = raw.slice(0, split);
        const action = raw.slice(split + 1);
        // S33: an unguarded `await` in an async onclick. A failed "Exit game"
        // produced an unhandled rejection and left the overlay open with the
        // card still claiming "Running" -- the user had no way to tell the
        // request failed, and the game they were still paying attention to was
        // still running. `sessions.js:229-233` wraps the identical call.
        try {
          await api('/api/session/control',{method:'POST',body:JSON.stringify({launch_id,action})});
        } catch (error) {
          notify(error.message);
          return;
        }
        $('bigBoxPause').hidden = true;
        // FE-26: Pause/Resume/Exit never refreshed AppState.runningGames, so
        // reopening the panel redrew the same stale "Running" card -- including
        // right after "Exit game". Exiting closes the panel outright; a pause or
        // resume re-reads the session list before reopening it.
        if (action === 'stop' || action === 'kill') {
          closeBigBoxPause();
          await refreshRunningGames();
          return;
        }
        await refreshRunningGames();
        openBigBoxPause();
      });
      document.querySelectorAll('[data-pause-doc]').forEach(button => button.onclick = () => {
        const [gameId,index] = button.dataset.pauseDoc.split(':');
        const targetGame = AppState.games.find(item => item.id === Number(gameId));
        if (targetGame) openReader(targetGame,Number(index));
      });
      if ($('pauseMoment')) $('pauseMoment').onclick = () => captureMomentInteractive(game, { trigger: 'pause', launchId: session.launch_id });
      if ($('pauseClip')) $('pauseClip').onclick = async () => { try { await captureClip({ game, launchId: session.launch_id }); } catch (error) { notify(error.message); } };
      if ($('pauseAchievements')) $('pauseAchievements').onclick = () => {
        $('bigBoxPause').hidden = true;
        const dialog = $('bigBoxAchievementsDialog');
        renderAchievementTabs($('bigBoxAchievementsContent'), game || {});
        const close = $('closeBigBoxAchievements');
        if (close) close.onclick = () => dialog.close();
        if (!dialog.open) openDialog(dialog);
      };
      if ($('pauseHighscores')) $('pauseHighscores').onclick = async () => {
        const target = $('bigBoxPauseHighscores');
        try {
          const result = await api(`/api/v2/highscores/table?id=${game.id}`);
          target.innerHTML = result.parsed
            ? `<input type="search" id="bigBoxHighscoreSearch" placeholder="Search scores" aria-label="Search scores"><table><thead><tr><th>Rank</th><th>Score</th><th>Name</th></tr></thead><tbody>${result.scores.map(row => `<tr><td>${escapeHtml(String(row.rank ?? ''))}</td><td>${escapeHtml(String(row.score ?? ''))}</td><td>${escapeHtml(row.name || '')}</td></tr>`).join('')}</tbody></table>`
            : escapeHtml(result.message || 'Not parsed (install hi2txt).');
          const search = $('bigBoxHighscoreSearch');
          if (search) search.oninput = () => {
            const query = search.value.trim().toLowerCase();
            target.querySelectorAll('tbody tr').forEach(row => {
              row.hidden = Boolean(query) && !row.textContent.toLowerCase().includes(query);
            });
          };
        } catch (error) {
          target.textContent = error.message;
        }
      };
      if ($('pauseExportHighscores')) $('pauseExportHighscores').onclick = async () => {
        try {
          const result = await api('/api/highscores/export',{method:'POST',body:JSON.stringify({id:game.id})});
          notify(t('notify.library.high_scores_exported', {count: result.files.length}));
        } catch (error) { notify(error.message); }
      };
      if ($('pauseImportHighscores')) $('pauseImportHighscores').onclick = async () => {
        // FE-15: the server reads a *folder* (`highscores.json` or every file in
        // it), so a file picker could never supply a path it accepts and every
        // import ended in 404 "No high score files found".
        const path = await nativePickFolder('Choose a MAME high score folder');
        if (!path) return;
        try {
          const result = await api('/api/highscores/import',{method:'POST',body:JSON.stringify({id:game.id,path})});
          notify(`${result.restored.length} high score file(s) imported`);
        } catch (error) { notify(error.message); }
      };
      $('bigBoxPause').hidden = false;
      // Give the gamepad something to activate: A clicks the focused button.
      $('bigBoxPauseActions').querySelector('button')?.focus();
    }
    function startScreenSaver() {
      const visible = filteredBigBoxGames();
      if (!visible.length) return;
      const game = visible[Math.floor(Math.random() * visible.length)];
      AppState.screenSaverGame = game;
      const video = $('screenSaverVideo');
      if (game.has_video) {
        // A poster would only flash before the first frame.
        video.removeAttribute('poster');
        video.src = media(game, 'video');
      } else {
        // FE-73: a cover is not a decodable video track, so the old `src` assignment
        // left a black screen for every game without a video snap. The cover belongs
        // in `poster`, and `load()` drops the previous game's decoder.
        video.pause();
        video.removeAttribute('src');
        video.load();
        if (game.has_cover) video.poster = coverSource(game);
        else video.removeAttribute('poster');
      }
      $('screenSaverTitle').textContent = game.name;
      $('screenSaverPlatform').textContent = game.platform || 'Game';
      if ($('screenSaverStats')) {
        const stats = screenSaverStats(game);
        $('screenSaverStats').textContent = stats;
        $('screenSaverStats').hidden = !stats;
      }
      $('screenSaver').hidden = false;
    }
    function stopScreenSaver() {
      if ($('screenSaver').hidden) return;
      $('screenSaver').hidden = true;
      const video = $('screenSaverVideo');
      video.pause();
      video.removeAttribute('src');
      video.removeAttribute('poster');
      // FE-73: dropping `src` alone leaves the previous element playing into a
      // detached decoder; `load()` is what actually cancels it.
      video.load();
      AppState.screenSaverGame = null;
      AppState.bigBoxLastInput = performance.now();
    }
    async function favoriteBigBox() {
      const game = AppState.bigBoxGames[AppState.bigBoxIndex];
      if (game) {
        try {
          await api('/api/favorite',{method:'POST',body:JSON.stringify({id:game.id,game_id:game.game_id})});
          await refresh();
          AppState.bigBoxGames = filteredBigBoxGames();
          if (!AppState.bigBoxGames.length) { closeBigBox(); notify(t('bigbox.empty_view_now_empty')); return; }
          AppState.bigBoxIndex = Math.max(0,AppState.bigBoxGames.findIndex(g => g.id === game.id));
          renderBigBox();
        } catch(error) { notify(error.message); }
      }
    }
    // Gamepad surface handlers for the unified loop (gamepad.js): each tick the
    // loop dispatches to the highest-priority active surface, so these handle
    // one frame of input each and never schedule frames themselves.
    function firstGamepad() {
      const pads = navigator.getGamepads ? [...navigator.getGamepads()].filter(Boolean) : [];
      return pads[0];
    }
    function bigBoxPadState(pad) {
      const mapping = {...defaultControllerMap,...AppState.appSettings.controller_map};
      const pressed = action => Boolean(pad.buttons[mapping[action]]?.pressed);
      return {left:pad.buttons[14]?.pressed || pad.axes[0] < -.6,right:pad.buttons[15]?.pressed || pad.axes[0] > .6,up:pad.buttons[12]?.pressed || pad.axes[1] < -.6,down:pad.buttons[13]?.pressed || pad.axes[1] > .6,play:pressed('play'),back:pressed('back'),favorite:pressed('favorite'),random:pressed('random'),pageLeft:pressed('page_left'),pageRight:pressed('page_right'),pause:pressed('pause'),menu:pressed('menu')};
    }
    function focusPauseButton(buttons, offset) {
      if (!buttons.length) return;
      let index = buttons.indexOf(document.activeElement);
      if (index < 0) index = offset > 0 ? 0 : buttons.length - 1;
      else index = (index + offset + buttons.length) % buttons.length;
      buttons[index].focus();
    }
    function pollBigBoxPause() {
      if (document.hidden || !document.hasFocus()) {
        stopGamepadLoop();
        return;
      }
      const pad = firstGamepad();
      if (!pad) return;
      const current = bigBoxPadState(pad);
      const edge = action => current[action] && !AppState.gamepadState[action];
      const edged = Object.fromEntries(Object.keys(current).map(action => [action, edge(action)]));
      const buttons = [...$('bigBoxPauseActions').querySelectorAll('button')].filter(button => !button.disabled);
      const action = firstEdge(edged, ['play', 'back']);
      if (!action) {
        if (edge('up') || edge('left')) focusPauseButton(buttons, -1);
        if (edge('down') || edge('right')) focusPauseButton(buttons, 1);
      } else if (action === 'play') {
        const focused = document.activeElement?.closest?.('#bigBoxPause button');
        (focused || buttons[0])?.click();
      } else if (action === 'back') {
        closeBigBoxPause();
      }
      if (Object.keys(current).some(edge)) AppState.bigBoxLastInput = performance.now();
      AppState.gamepadState = current;
    }
    function pollBigBoxGamepads() {
      if (document.hidden || !document.hasFocus()) {
        stopGamepadLoop();
        return;
      }
      const pad = firstGamepad();
      if (pad) {
        const current = bigBoxPadState(pad);
        const edge = action => current[action] && !AppState.gamepadState[action];
        if (AppState.gamepadState.back && !current.back) releaseBigBoxBack();
        if (bigBoxTypingActive() || document.querySelector('dialog[open]')) {
          AppState.gamepadState = current;
          return;
        }
        if (!$('screenSaver').hidden && Object.keys(current).some(edge)) {
          const game = AppState.screenSaverGame;
          stopScreenSaver();
          if (edge('play') && game) activateCurrentGame(game);
          AppState.gamepadState = current;
          return;
        }
        if (partyOverlayOpen()) {
          partyGamepad(edge);
        } else if (bigBoxContinueOpen()) {
          handleBigBoxContinueGamepad(edge);
        } else if (!$('bigBoxMenu').hidden) {
          const controls = [...$('bigBoxMenu').querySelectorAll('select:not([disabled]), button:not([disabled])')]
            .filter(el => !el.hidden && !el.closest('[hidden]'));
          let active = controls.indexOf(document.activeElement);
          if (active < 0) active = 0;
          if (edge('up')) {
            active = (active - 1 + controls.length) % controls.length;
            controls[active]?.focus();
          }
          if (edge('down')) {
            active = (active + 1) % controls.length;
            controls[active]?.focus();
          }
          if (edge('left') || edge('right')) {
            const focused = controls[active];
            const change = edge('left') ? -1 : 1;
            if (focused?.tagName === 'SELECT' && focused.options.length) {
              focused.selectedIndex = (focused.selectedIndex + change + focused.options.length) % focused.options.length;
            }
          }
          if (edge('play')) {
            const focused = controls[active];
            consumeGamepadButtons();
            if (focused?.tagName === 'BUTTON') focused.click();
            else applyBigBoxMenu();
            return;
          }
          if (edge('back') || edge('menu')) {
            closeBigBoxMenu();
            return;
          }
        } else {
          const edged = Object.fromEntries(Object.keys(current).map(action => [action, edge(action)]));
          const action = firstEdge(edged, ACTION_ORDER);
          if (!action) {
            if (edge('left') || edge('up')) moveBigBox(-1);
            if (edge('right') || edge('down')) moveBigBox(1);
          } else if (action === 'play') {
            const target = AppState.bigBoxGames[AppState.bigBoxIndex];
            if (target) activateCurrentGame(target);
          } else if (action === 'back') {
            startBigBoxBack();
          } else if (action === 'favorite') {
            favoriteBigBox();
          } else if (action === 'random') {
            AppState.bigBoxIndex = Math.floor(Math.random() * AppState.bigBoxGames.length);
            renderBigBox();
          } else if (action === 'pageLeft') {
            moveBigBox(-10);
          } else if (action === 'pageRight') {
            moveBigBox(10);
          } else if (action === 'pause') {
            if (AppState.runningGames.length) openBigBoxPause();
          } else if (action === 'menu') {
            openBigBoxMenu();
          }
        }
        if (Object.keys(current).some(edge)) AppState.bigBoxLastInput = performance.now();
        AppState.gamepadState = current;
      }
      // Attract mode must not cover an open overlay: the pause panel and the
      // Party game-night overlay both own the screen while visible.
      // (Port: this guard was dropped by a461edd; restored.)
      if ($('screenSaver').hidden && $('bigBoxMenu').hidden && $('bigBoxPause').hidden && !bigBoxContinueOpen() && !partyOverlayOpen() && !oskIsOpen() && !document.querySelector('dialog[open]') && (() => {
        const delay = Number(AppState.appSettings.attract_mode_seconds ?? AppState.appSettings.screensaver_seconds ?? 0);
        return delay && performance.now() - AppState.bigBoxLastInput >= delay * 1000;
      })()) startScreenSaver();
    }

    registerGamepadSurface({ priority: 10, isActive: bigBoxPauseOpen, tick: pollBigBoxPause });
    registerGamepadSurface({ priority: 30, isActive: () => !$('bigBox')?.hidden, tick: pollBigBoxGamepads, wantsLoop: () => !$('bigBox')?.hidden });

    if (typeof document !== 'undefined') {
      window.addEventListener('openbox:theme-changed', event => {
        if (!$('bigBox') || $('bigBox').hidden) return;
        const soundGen = ++themeSoundGen;
        configureThemeSounds(event.detail?.theme || AppState.appSettings.theme, {
          enabled: AppState.appSettings.bigbox_sounds_enabled !== false,
        }).then(() => startBigBoxThemeMusic(soundGen)).catch(() => {});
      });
      window.addEventListener('pagehide', () => { pointerNavigator?.destroy(); pointerNavigator = null; });
      // (visibilitychange/gamepad lifecycle is owned by the unified loop in gamepad.js)
      $('bigBoxHybridSearch')?.addEventListener('focus', () => { AppState.bigBoxSearchMode = true; });
      $('partyMenuButton')?.addEventListener('click', () => { closeBigBoxMenu(); openParty(); });
      $('bigBoxContinueMenuButton')?.addEventListener('click', () => { closeBigBoxMenu(); openBigBoxContinue(); });
      document.addEventListener('keydown', event => {
        if (!$('bigBox') || $('bigBox').hidden) return;
        if (event.key === 'Escape' && bigBoxContinueOpen()
          && !oskIsOpen() && !document.querySelector('dialog[open]')
          && $('bigBoxPause')?.hidden !== false) {
          event.preventDefault();
          event.stopPropagation();
          closeBigBoxContinue({ restoreFocus: true });
          return;
        }
        if (!event.defaultPrevented && (event.key === 'c' || event.key === 'C') && !event.ctrlKey && !event.metaKey && !event.altKey
          && !bigBoxTypingActive() && $('screenSaver')?.hidden !== false
          && $('bigBoxMenu')?.hidden && $('bigBoxPause')?.hidden
          && !bigBoxContinueOpen() && !partyOverlayOpen() && !document.querySelector('dialog[open]')) {
          const derived = syncBigBoxContinueVisibility();
          if (!derived.restricted && derived.items.length) {
            event.preventDefault();
            openBigBoxContinue();
          }
        }
      });
      document.addEventListener('continue:pins-changed', () => {
        if ($('bigBox') && !$('bigBox').hidden) {
          syncBigBoxContinueVisibility();
          if (bigBoxContinueOpen()) renderBigBoxContinue();
        }
      });
      document.addEventListener('app:state-refreshed', () => {
        if ($('bigBox') && !$('bigBox').hidden) {
          syncBigBoxContinueVisibility();
          if (bigBoxContinueOpen()) renderBigBoxContinue();
        }
      });
      $('bigBoxHybridSearch')?.addEventListener('blur', () => { AppState.bigBoxSearchMode = false; });
      $('bigBoxStartupVideo')?.addEventListener('ended', () => {
        const video = $('bigBoxStartupVideo');
        if (!video) return;
        video.classList.add('startup-video-done');
        setTimeout(() => { if (video.classList.contains('startup-video-done')) video.hidden = true; }, 300);
      });
      $('bigBoxStartupVideo')?.addEventListener('error', () => dismissStartupVideo());
      document.addEventListener('keydown', () => {
        if ($('bigBoxStartupVideo') && !$('bigBoxStartupVideo').hidden) dismissStartupVideo();
      }, true);
      document.addEventListener('pointerdown', () => {
        if ($('bigBoxStartupVideo') && !$('bigBoxStartupVideo').hidden) dismissStartupVideo();
      }, true);
      $('bigBoxHybridSearch')?.addEventListener('input', event => {
        AppState.bigBoxHybridQuery = event.target.value.trim();
        if (dnaSearchMode() === 'smart' && AppState.bigBoxHybridQuery) {
          const filters = AppState.bigBoxPlatform !== 'all' ? { platform: AppState.bigBoxPlatform } : {};
          scheduleBigBoxSmartSearch(AppState.bigBoxHybridQuery, filters, (error, payload) => {
            if (!$('bigBox') || $('bigBox').hidden) return;
            if (error) { if ($('bigBoxStatus')) $('bigBoxStatus').textContent = error.message; return; }
            applyBigBoxDnaResults(payload);
          });
          return;
        }
        cancelBigBoxSmartSearch();
        AppState.games.forEach(item => { delete item._dnaWhy; });
        AppState.bigBoxGames = filteredBigBoxGames();
        AppState.bigBoxIndex = 0;
        renderBigBox();
      });
      $('bigBoxDnaToggle')?.addEventListener('click', () => {
        setDnaSearchMode(dnaSearchMode() === 'smart' ? 'title' : 'smart', { search: false });
        const input = $('bigBoxHybridSearch');
        if (input && !input.hidden) input.dispatchEvent(new Event('input', { bubbles: true }));
        else renderBigBox();
      });
    }

if (typeof document !== 'undefined') {
  document.addEventListener('localechange', () => {
    if ($('bigBox') && !$('bigBox').hidden) renderBigBox();
    if (bigBoxContinueOpen()) renderBigBoxContinue();
  });
}

export { openBigBox, closeBigBox, libraryMusicSource, filteredBigBoxGames, openBigBoxMenu, closeBigBoxMenu, applyBigBoxMenu, moveBigBox, renderBigBox, applyLibraryMusic, openBigBoxPause, closeBigBoxPause, bigBoxPauseOpen, openBigBoxContinue, closeBigBoxContinue, bigBoxContinueOpen, startScreenSaver, stopScreenSaver, favoriteBigBox, activateCurrentGame, bigBoxTypingActive, startBigBoxBack, releaseBigBoxBack, syncPointerNavigator };
