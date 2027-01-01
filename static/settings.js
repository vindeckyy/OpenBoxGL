import { $, escapeHtml, formatBytes, defaultBadges, defaultControllerMap, fact, motionMs, applyFontFamily, apiPath } from './util.js';
import { AppState, api, notify, token, nativeCaps, selectedIds, playlistFor, applySidebarVisibility, nativePickFile, nativePickFolder, nativeReveal, nativeOpenExternal } from './state.js';
import { refresh, render, renderGrid, openRepairWizard, openDuplicatesDialog } from './library.js';
import { applyLibraryMusic, syncPointerNavigator } from './bigbox.js';
import { confirmAction, promptInput, closeDialog, openDialog } from './dialogs.js';
import { openSetupCenter, markSetupDismissed, setupDismissedPersisted, waitForJob } from './setup.js';
import { subscribe } from './events.js';
import { t } from './i18n.js';
import { FACADE_ACTIVE } from './machines.js';
import { emulatorFieldLabel, readEmulatorSettingsValues } from './emulators.js';
import { initDefs } from './defs.js';
import { openHealthScore, renderHealthScoreCard, initHealthSse } from './health.js';
import { pluginSettingsFields, collectPluginSettings, renderPluginSettings } from './plugin_form.js';
import { initLibraryStorage } from './library_storage.js';
import { initCompatReport } from './compat.js';



    let settingsCategory = 'library';
    const SETTINGS_HELP = {
      library: 'settings.help_library',
      imports: 'settings.help_imports',
      metadata: 'settings.help_metadata',
      launching: 'settings.help_launching',
      sessions: 'settings.help_sessions',
      bigbox: 'settings.help_bigbox',
      integrations: 'settings.help_integrations',
      appearance: 'settings.help_appearance',
      controller: 'settings.help_controller',
      plugins: 'settings.help_plugins',
      advanced: 'settings.help_advanced',
      about: 'settings.help_about',
    };

    const SIDEBAR_SECTION_LABELS = {
      search: () => t('sidebar.search'),
      view: () => t('sidebar.view'),
      filters: () => t('sidebar.filters'),
      platforms: () => t('sidebar.platforms'),
      playlists: () => t('sidebar.playlists'),
      explorer: () => t('sidebar.explorer'),
    };
    function currentSidebarOrder() {
      const valid = Object.keys(SIDEBAR_SECTION_LABELS);
      const saved = (AppState.appSettings.sidebar_sections || []).filter(section => valid.includes(section));
      const listed = [...document.querySelectorAll('[data-sidebar-order]')].map(row => row.dataset.sidebarOrder);
      const source = listed.length ? listed : saved;
      return [...new Set([...source, ...valid])];
    }
    function renderSidebarOrder(order = currentSidebarOrder()) {
      const container = $('sidebarOrderList');
      if (!container) return;
      container.innerHTML = order.map((section, index) => `<div class="playlist-row" data-sidebar-order="${section}"><span>${escapeHtml(SIDEBAR_SECTION_LABELS[section]())}</span><button type="button" class="icon-button" data-sidebar-move="${section}" data-direction="-1" ${index === 0 ? 'disabled' : ''} aria-label="Move ${escapeHtml(SIDEBAR_SECTION_LABELS[section]())} up">↑</button><button type="button" class="icon-button" data-sidebar-move="${section}" data-direction="1" ${index === order.length - 1 ? 'disabled' : ''} aria-label="Move ${escapeHtml(SIDEBAR_SECTION_LABELS[section]())} down">↓</button></div>`).join('');
      container.querySelectorAll('[data-sidebar-move]').forEach(button => {
        button.onclick = () => {
          const orderNow = currentSidebarOrder();
          const index = orderNow.indexOf(button.dataset.sidebarMove);
          const target = index + Number(button.dataset.direction);
          if (index < 0 || target < 0 || target >= orderNow.length) return;
          [orderNow[index], orderNow[target]] = [orderNow[target], orderNow[index]];
          renderSidebarOrder(orderNow);
        };
      });
    }

    const KEYBOARD_DEFAULTS = {
      play: 'Enter', back: 'Escape', favorite: 'f', random: 'r',
      page_left: 'PageUp', page_right: 'PageDown', pause: 'p', menu: 'm',
      search: '/', settings: 'Ctrl+,', reader_prev: 'ArrowLeft', reader_next: 'ArrowRight',
    };
    const KEYBOARD_LABELS = {
      play: 'Play / activate', back: 'Back', favorite: 'Favorite', random: 'Random game',
      page_left: 'Previous page', page_right: 'Next page', pause: 'Pause menu', menu: 'Filter and sort menu',
      search: 'Search', settings: 'Open settings', reader_prev: 'Reader previous page', reader_next: 'Reader next page',
    };
    // Mirrors handlers/settings.py::KEY_SPEC_RE. A captured spec that the
    // server would reject must fail here first, with the offending input
    // focused, instead of surfacing as a generic save error.
    const KEY_SPEC_RE = /^(?:(?:Ctrl|Alt|Shift)\+)*(?:Key[A-Z]|Digit[0-9]|F(?:[1-9]|1[0-2])|Arrow(?:Left|Right|Up|Down)|Page(?:Up|Down)|Home|End|Enter|Escape|Space|Tab|Backspace|[A-Za-z0-9,./;'\[\]\\=-])$/;
    const DIRECTION_ACTIONS = new Set(['page_left', 'page_right']);
    let keyboardCaptureAction = '';
    // FE-132: "Press a key" arms a document-level capture listener that swallows
    // the next keypress anywhere in the app. Closing Settings without pressing a
    // key (`Esc`, the × button, a category switch to another dialog) left it
    // armed, so the next key the user typed went into a binding instead of the
    // app. Disarming is one place, and the dialog's close event calls it.
    function resetKeyboardCapture() {
      if (!keyboardCaptureAction) return;
      keyboardCaptureAction = '';
      document.querySelectorAll('[data-keyboard-capture]').forEach(button => { button.textContent = 'Press a key'; });
    }
    function renderKeyboardMap() {
      const container = $('keyboardMapInputs');
      if (!container) return;
      const mapping = { ...KEYBOARD_DEFAULTS, ...(AppState.appSettings.keyboard_map || {}) };
      container.innerHTML = Object.entries(KEYBOARD_LABELS).map(([action, label]) => `<div class="field"><span>${escapeHtml(label)}</span><span class="path-input-row"><input data-keyboard-action="${action}" value="${escapeHtml(mapping[action] || '')}" maxlength="40"><button type="button" class="icon-button" data-keyboard-capture="${action}">Press a key</button></span></div>`).join('');
      container.querySelectorAll('[data-keyboard-capture]').forEach(button => {
        button.onclick = () => {
          keyboardCaptureAction = button.dataset.keyboardCapture;
          button.textContent = 'Press a key…';
          button.focus();
          showMappingError('keyboardMapError', '');
        };
      });
    }
    function keySpecFromEvent(event) {
      const parts = [];
      if (event.ctrlKey) parts.push('Ctrl');
      if (event.altKey) parts.push('Alt');
      if (event.shiftKey) parts.push('Shift');
      let key = event.key === ' ' ? 'Space' : event.key;
      if (key === '+') return '';
      parts.push(key);
      return parts.join('+');
    }
    document.addEventListener('keydown', event => {
      if (!keyboardCaptureAction) return;
      if (['Control', 'Alt', 'Shift', 'Meta'].includes(event.key)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      const input = document.querySelector(`[data-keyboard-action="${keyboardCaptureAction}"]`);
      const action = keyboardCaptureAction;
      resetKeyboardCapture();
      const spec = keySpecFromEvent(event);
      if (!spec || !KEY_SPEC_RE.test(spec)) {
        showMappingError('keyboardMapError', `${event.key} cannot be captured for ${KEYBOARD_LABELS[action] || action}.`);
        input?.focus();
        return;
      }
      if (input) input.value = spec;
      if (validateKeyboardMap()) input?.focus();
    }, true);
    function keyboardMappingInputs() {
      return [...document.querySelectorAll('[data-keyboard-action]')];
    }
    function controllerMappingInputs() {
      return [...document.querySelectorAll('[data-controller]')];
    }
    function showMappingError(id, message) {
      const target = $(id);
      if (!target) return;
      target.hidden = !message;
      target.textContent = message || '';
    }
    async function validateControllerMap({ prompt = true } = {}) {
      const inputs = controllerMappingInputs();
      if (!inputs.length) return true;
      // FE-89: this pass rewrote `dataset.previous` as it walked the inputs, so a
      // swap asked for from the *later* input read the earlier input's brand-new
      // value as its "previous" one and left both fields on the same button. The
      // last validated values are snapshotted for the whole pass and only written
      // back once the map is good.
      const committed = new Map(inputs.map(input => [input, String(input.dataset.previous ?? '')]));
      const seen = new Map();
      for (const input of inputs) {
        const value = String(input.value ?? '').trim();
        if (!value) continue;
        const other = seen.get(value);
        if (!other) { seen.set(value, input); continue; }
        if (!prompt) {
          showMappingError('controllerMapError', `Button ${value} is assigned to both ${other.dataset.controller} and ${input.dataset.controller}.`);
          input.focus();
          return false;
        }
        const swap = await confirmAction({ title: 'Swap controller buttons', message: `Button ${value} is already assigned to ${other.dataset.controller}. Swap assignments?` });
        if (swap) {
          // The field the user just edited keeps their new button; the field it
          // collides with takes the edited field's previous one.
          const edited = committed.get(input) !== value ? input : other;
          const displaced = edited === input ? other : input;
          displaced.value = committed.get(edited) || '';
          showMappingError('controllerMapError', '');
          return validateControllerMap({ prompt: false });
        }
        input.value = committed.get(input) || '';
        showMappingError('controllerMapError', '');
        return validateControllerMap({ prompt: false });
      }
      for (const input of inputs) {
        if (!String(input.value ?? '').trim()) continue;
        const value = Number(input.value);
        if (!Number.isInteger(value) || value < 0 || value > 31) {
          showMappingError('controllerMapError', `Button for ${input.dataset.controller} must be 0 through 31.`);
          input.focus();
          return false;
        }
        if ([12, 13, 14, 15].includes(value) && !DIRECTION_ACTIONS.has(input.dataset.controller)) {
          if (!prompt) {
            showMappingError('controllerMapError', `Button ${value} is the D-pad on most controllers.`);
            return false;
          }
          const keep = await confirmAction({ title: 'Keep D-pad button?', message: `Button ${value} is the D-pad on most controllers. Keep it for ${input.dataset.controller}?` });
          if (!keep) {
            input.value = committed.get(input) || '';
            showMappingError('controllerMapError', '');
            return validateControllerMap({ prompt: false });
          }
        }
      }
      // The map validated: every field's value becomes its "previous" one.
      for (const input of inputs) input.dataset.previous = input.value;
      showMappingError('controllerMapError', '');
      return true;
    }
    function validateKeyboardMap() {
      const seen = new Map();
      for (const input of keyboardMappingInputs()) {
        const value = String(input.value || '').trim();
        if (!value) continue;
        if (!KEY_SPEC_RE.test(value)) {
          showMappingError('keyboardMapError', `${value} is not a supported shortcut for ${KEYBOARD_LABELS[input.dataset.keyboardAction] || input.dataset.keyboardAction}.`);
          input.focus();
          return false;
        }
        const key = value.toLowerCase();
        if (seen.has(key)) {
          showMappingError('keyboardMapError', `${value} is assigned to both ${seen.get(key)} and ${input.dataset.keyboardAction}.`);
          input.focus();
          return false;
        }
        seen.set(key, input.dataset.keyboardAction);
      }
      showMappingError('keyboardMapError', '');
      return true;
    }

    // Server notices carry a translation key plus the English text as fallback.
    function localizedNotification(item) {
      const pick = (key, fallback) => {
        if (!key) return fallback;
        const text = t(key, item.params || {});
        return text && text !== key ? text : fallback;
      };
      return { title: pick(item.title_key, item.title), body: pick(item.body_key, item.body) };
    }

    // ── Custom gamescope presets editor (1.8.0) ────────────────────────────
    function gamescopePresetRow(preset, index) {
      return `<div class="gamescope-preset-row" data-preset-row="${index}">
        <input class="preset-name" placeholder="Name" value="${escapeHtml(preset.name || '')}" aria-label="Preset name">
        <input class="preset-width" type="number" min="0" max="7680" placeholder="Width" value="${preset.width || ''}" aria-label="Width">
        <input class="preset-height" type="number" min="0" max="4320" placeholder="Height" value="${preset.height || ''}" aria-label="Height">
        <input class="preset-refresh" type="number" min="0" max="1000" placeholder="Hz" value="${preset.refresh || ''}" aria-label="Refresh rate">
        <label class="check preset-flag"><input type="checkbox" class="preset-fsr" ${preset.fsr ? 'checked' : ''}> FSR</label>
        <label class="check preset-flag"><input type="checkbox" class="preset-integer" ${preset.integer ? 'checked' : ''}> Int</label>
        <label class="check preset-flag"><input type="checkbox" class="preset-stretch" ${preset.stretch ? 'checked' : ''}> Stretch</label>
        <label class="check preset-flag"><input type="checkbox" class="preset-borderless" ${preset.borderless ? 'checked' : ''}> Borderless</label>
        <input class="preset-extra" placeholder="Extra gamescope args" value="${escapeHtml((Array.isArray(preset.extra_args) ? preset.extra_args : String(preset.extra_args || '').split(/\s+/).filter(Boolean)).join(' '))}" aria-label="Extra gamescope arguments">
        <button type="button" class="icon-button preset-delete" aria-label="Remove preset">×</button>
      </div>`;
    }

    function renderGamescopePresets(presets) {
      const container = $('gamescopeCustomPresets');
      if (!container) return;
      container.innerHTML = (presets || []).map((preset, index) => gamescopePresetRow(preset, index)).join('');
      container.querySelectorAll('.preset-delete').forEach(button => button.onclick = () => {
        button.closest('[data-preset-row]').remove();
      });
    }

    function collectGamescopePresets() {
      return [...document.querySelectorAll('#gamescopeCustomPresets [data-preset-row]')].map(row => ({
        name: row.querySelector('.preset-name').value.trim(),
        width: Number(row.querySelector('.preset-width').value) || 0,
        height: Number(row.querySelector('.preset-height').value) || 0,
        refresh: Number(row.querySelector('.preset-refresh').value) || 0,
        fsr: row.querySelector('.preset-fsr').checked,
        integer: row.querySelector('.preset-integer').checked,
        stretch: row.querySelector('.preset-stretch').checked,
        borderless: row.querySelector('.preset-borderless').checked,
        extra_args: row.querySelector('.preset-extra').value.trim().split(/\s+/).filter(Boolean),
      }));
    }

    // Controller bench gamepad polling (1.7.2)
    let benchRAF = 0;
    let benchSticks = [];
    let benchButtons = [];

    function startControllerBench() {
      const svg = document.querySelector('#controllerBench .gamepad-svg');
      if (!svg) return;
      benchSticks = [...svg.querySelectorAll('.gamepad-stick')];
      benchButtons = [...svg.querySelectorAll('.gamepad-btn')];
      stopControllerBench();
      pollControllerBench();
    }

    function stopControllerBench() {
      if (benchRAF) { cancelAnimationFrame(benchRAF); benchRAF = 0; }
      benchSticks.forEach(s => { s.classList.remove('active'); s.setAttribute('transform', ''); });
      benchButtons.forEach(b => b.classList.remove('active'));
      const status = $('controllerBenchStatus');
      if (status) status.textContent = 'Connect a controller to test inputs.';
    }

    function pollControllerBench() {
      const pads = navigator.getGamepads ? [...navigator.getGamepads()].filter(Boolean) : [];
      const status = $('controllerBenchStatus');
      if (!pads.length) {
        benchSticks.forEach(s => { s.classList.remove('active'); s.setAttribute('transform', ''); });
        benchButtons.forEach(b => b.classList.remove('active'));
        if (status) status.textContent = 'Connect a controller to test inputs.';
      } else {
        const pad = pads[0];
        if (status) status.textContent = `${pad.id || 'Controller'} · ${pad.buttons.length} buttons · ${pad.axes.length} axes`;
        // Map buttons 0-3 to the 4 SVG buttons
        benchButtons.forEach((btn, i) => {
          const pressed = pad.buttons[i] && pad.buttons[i].pressed;
          btn.classList.toggle('active', Boolean(pressed));
        });
        // Map axes to sticks: axes[0,1] → left stick, axes[2,3] → right stick
        benchSticks.forEach((stick, i) => {
          const ax = pad.axes[i * 2] || 0;
          const ay = pad.axes[i * 2 + 1] || 0;
          const mag = Math.hypot(ax, ay);
          stick.classList.toggle('active', mag > 0.15);
          if (mag > 0.05) stick.setAttribute('transform', `translate(${(ax * 6).toFixed(1)} ${(ay * 6).toFixed(1)})`);
          else stick.setAttribute('transform', '');
        });
      }
      benchRAF = requestAnimationFrame(pollControllerBench);
    }

    function applySettingsVisibility() {
      // FE-96: `.settings-field` markup is also rendered *outside* this dialog —
      // the plugin form appears in `#storefrontDialog` and `#pluginsDialog`, both
      // of which take the same `data-settings-panel` attribute. A document-wide
      // pass hid those plugin fields whenever Settings was searched or a tab other
      // than "plugins" was selected.
      const dialog = $('settingsDialog');
      const search = $('settingsSearch');
      const query = (search?.value || '').toLowerCase().trim();
      let matches = 0;
      (dialog || document).querySelectorAll('.settings-field').forEach(field => {
        if (field.hasAttribute('data-settings-exempt') || (search && field.contains(search))) {
          field.hidden = false;
          return;
        }
        const panels = (field.dataset.settingsPanel || '').split(/\s+/).filter(Boolean);
        if (!panels.length) console.warn('settings: field without data-settings-panel', field.id || field.dataset.setting || field.className);
        const inCategory = panels.includes(settingsCategory);
        const haystack = `${field.dataset.setting || ''} ${field.textContent || ''}`.toLowerCase();
        const matchesSearch = !query || haystack.includes(query);
        if (query) {
          field.hidden = !matchesSearch;
          if (matchesSearch) matches += 1;
        } else {
          field.hidden = !inCategory;
        }
      });
      const count = $('settingsSearchCount');
      if (count) {
        count.hidden = !query;
        count.textContent = query ? `${matches} setting${matches === 1 ? '' : 's'}` : '';
      }
      let empty = document.querySelector('#settingsSearchEmpty');
      if (query && !matches) {
        if (!empty) {
          empty = document.createElement('p');
          empty.id = 'settingsSearchEmpty';
          empty.className = 'description';
          empty.dataset.settingsExempt = 'search';
          empty.textContent = 'No settings match this search.';
          $('settingsSearch').after(empty);
        }
      } else if (empty) empty.remove();
    }

    function showSettingsCategory(category) {
      settingsCategory = category;
      const help = $('settingsCategoryHelp');
      if (help) help.textContent = t(SETTINGS_HELP[category] || 'settings.help_default');
      // FE-96: scoped like the field pass above; the nav only exists in Settings.
      ($('settingsDialog') || document).querySelectorAll('.settings-nav-item').forEach(button => {
        button.classList.toggle('active', button.dataset.settingsCategory === category);
      });
      applySettingsVisibility();
      if (category === 'controller') startControllerBench();
      else stopControllerBench();
      if (category === 'imports' || category === 'library') refreshImportProgress();
    }

    function bindSettingsBrowse() {
      const dialog = $('settingsDialog');
      if (!dialog) return;
      dialog.querySelectorAll('button.path-browse').forEach(button => {
        button.onclick = async () => {
          const fieldId = button.dataset.browseFor;
          const kind = button.dataset.browseKind || 'file';
          const field = $(fieldId);
          if (!field) return;
          const title = `Choose ${fieldId.replace(/([A-Z])/g, ' $1').trim()}`;
          const path = kind === 'folder' ? await nativePickFolder(title) : await nativePickFile(title);
          if (!path) return;
          if (field.tagName === 'TEXTAREA') {
            const current = field.value.trim();
            field.value = current ? `${current}\n${path}` : path;
          } else field.value = path;
        };
      });
    }

    function filterSettings() {
      applySettingsVisibility();
    }
    async function completeWelcome() {
      try {
        AppState.appSettings = await api('/api/settings',{method:'POST',body:JSON.stringify({...collectSettings(),welcome_completed:true})});
        markSetupDismissed();
        $('setupCenter').close();
      } catch(error) { notify(error.message); }
    }
    function maybeShowWelcome() {
      if (!AppState.appSettings.welcome_completed && !AppState.games.length && !AppState.setupDismissed && !setupDismissedPersisted()) openSetupCenter();
    }
    function collectSettings() {
      return {
        watch_folders:$('watchFolders').value.split('\n').map(value => value.trim()).filter(Boolean),
        inspect_archives_on_import:$('inspectArchivesOnImport') ? $('inspectArchivesOnImport').checked : true,
        relink_moved_on_import:$('relinkMovedOnImport')?.value || 'auto',
        memories_import_enabled:$('memoriesImportEnabled').checked,
        memories_import_roots:$('memoriesImportRoots').value.split('\n').map(value => value.trim()).filter(Boolean),
        steamgrid_enabled:$('steamgridEnabled') ? $('steamgridEnabled').checked : true,
        cloud_folder:$('cloudFolder').value.trim(),
        library_sync_enabled:$('librarySyncEnabled')?.checked || false,
        screensaver_seconds:Number($('screensaverSeconds').value),
        startup_commands:$('startupCommands').value.split('\n').map(value => value.trim()).filter(Boolean),
        shutdown_commands:$('shutdownCommands').value.split('\n').map(value => value.trim()).filter(Boolean),
        track_session_history:$('trackSessionHistory').checked,
        session_recap_enabled:$('sessionRecapEnabled').checked,
        quick_resume_enabled:$('quickResumeEnabled')?.checked ?? true,
        moments_autocapture:$('momentsAutocapture')?.checked ?? true,
        state_retention:Number($('stateRetention')?.value)||1,
        ra_hardcore:$('raHardcore').checked,
        backup_on_close:$('backupOnClose').checked,
        backup_auto_enabled:$('backupAutoEnabled').checked,
        backup_auto_keep:Math.max(1, Number($('backupAutoKeep').value) || 4),
        health_rescan:$('healthRescanCadence')?.value || 'weekly',
        save_management_enabled:$('saveManagementEnabled')?.checked !== false,
        save_vault_enabled:$('saveVaultEnabled')?.checked !== false,
        save_vault_keep:Math.max(1, Math.min(50, Number($('saveVaultKeep')?.value) || 5)),
        save_vault_on_close:$('saveVaultOnClose')?.checked || false,
        save_vault_auto_days:Math.max(0, Math.min(365, Number($('saveVaultAutoDays')?.value) || 0)),
        save_backup_limit:Number($('saveBackupLimit').value),
        media_manifest_enabled:$('mediaManifestEnabled')?.checked !== false,
        media_download_limit:Number($('mediaDownloadLimit').value),
        media_download_limit_per_group:Number($('mediaDownloadLimitPerGroup').value),
        metadata_provider_priority:$('metadataProviderPriority').value.split(/[\n,]/).map(value => value.trim()).filter(Boolean),
        plugin_metadata_priority:$('pluginMetadataPriority').checked,
        auto_import_media_types:$('autoImportMediaTypes').value.split(',').map(value => value.trim()).filter(Boolean),
        region_priority:$('regionPriority').value.split(',').map(value => value.trim()).filter(Boolean),
        library_music:$('libraryMusic').value.trim(),
        video_bgm_mix:$('videoBgmMix').checked,
        bigbox_mode:$('bigBoxMode').value,
        bigbox_start_at_launch:$('bigBoxStartAtLaunch').checked,
        show_playlist_actions:$('showPlaylistActions').checked,
        dynamic_play_button:$('dynamicPlayButton').checked,
        show_insights:$('showInsights').checked,
        show_launch_badges:$('showLaunchBadges').checked,
        mood_match_enabled:$('moodMatchEnabled').checked,
        mood_match_bigbox:$('moodMatchBigbox').checked,
        hidden_sidebar_sections:[...document.querySelectorAll('[data-hide-section]:checked')].map(input => input.dataset.hideSection),
        sidebar_sections:currentSidebarOrder(),
        obs_auto_attach:$('obsAutoAttach').checked,
        obs_recording_path:$('obsRecordingPath').value.trim(),
        obs_replay_enabled:$('obsReplayEnabled')?.checked || false,
        obs_websocket_url:$('obsWebsocketUrl')?.value.trim() || '',
        obs_websocket_password:$('obsWebsocketPassword')?.value || '',
        household_stats_sharing:$('householdStatsSharing')?.checked || false,
        deals_enabled:$('dealsEnabled')?.checked || false,
        deals_poll_hours:Math.max(24, Math.min(720, Number($('dealsPollHours')?.value) || 168)),
        deals_min_drop_pct:Math.max(1, Math.min(90, Number($('dealsMinDropPct')?.value) || 10)),
        deals_store_cc:($('dealsStoreCc')?.value || 'us').trim().toLowerCase().slice(0, 2) || 'us',
        museum_kiosk_enabled:$('museumKioskEnabled')?.checked || false,
        progress_automation_enabled:$('progressAutomationEnabled').checked,
        progress_automation_play_minutes:Number($('progressAutomationMinutes').value),
        progress_automation_idle_days:Number($('progressAutomationIdleDays').value),
        progress_values:($('progressValues')?.value || '').split(',').map(value => value.trim()).filter(Boolean),
        progress_on_first_play:$('progressOnFirstPlay').value,
        backlog_progress_suggest:$('backlogProgressSuggest').checked,
        tracking_mode:$('trackingMode').value,
        tracking_delay:Number($('trackingDelay').value),
        tracking_frequency:Number($('trackingFrequency').value),
        apply_perf:$('applyPerf').value,
        auto_close_store_clients:$('autoCloseStoreClients').checked,
        image_group:$('defaultImageGroup').value,
        badge_visibility:[...document.querySelectorAll('[data-badge-setting]:checked')].map(input => input.dataset.badgeSetting),
        controller_map:Object.fromEntries([...document.querySelectorAll('[data-controller]')].map(input => [input.dataset.controller, input.value.trim() ? Number(input.value) : null]).filter(([, value]) => value !== null)),
        controller_types:($('controllerTypesSetting')?.value || '').split('\n').map(line => line.split('|').map(value => value.trim())).filter(parts => parts[0] && parts[1]).map(([id,name,kind]) => ({ id, name, kind: kind || id })),
        keyboard_map:Object.fromEntries(keyboardMappingInputs().map(input => [input.dataset.keyboardAction, input.value.trim()]).filter(([, value]) => value)),
        pointer_nav_enabled:$('pointerNavEnabled')?.value === 'on',
        mouse_wheel_nav:$('mouseWheelNav')?.value === 'on',
        spinner_sensitivity:Number($('spinnerSensitivity')?.value) || 6,
        bigbox_wheel_speed:Number($('bigBoxWheelSpeed')?.value) || 1,
        bigbox_back_hold_seconds:Number($('bigBoxBackHold')?.value) || 0,
        battery_indicator:$('batteryIndicator')?.checked !== false,
        bigbox_hidden_platforms:($('bigBoxHiddenPlatforms')?.value || '').split(',').map(value => value.trim()).filter(Boolean),
        bigbox_hidden_categories:($('bigBoxHiddenCategories')?.value || '').split(',').map(value => value.trim()).filter(Boolean),
        bigbox_hidden_playlists:($('bigBoxHiddenPlaylists')?.value || '').split(',').map(value => value.trim()).filter(Boolean),
        welcome_completed:AppState.appSettings.welcome_completed,
        locale:$('localeSetting').value,
        font_family:$('fontFamilySetting')?.value || 'system',
        currency:($('currencySetting')?.value || 'USD').trim().toUpperCase(),
        library_view:$('libraryViewSetting').value,
        cover_grouping:$('groupingSetting').value,
        custom_field_defs:($('customFieldDefs').value || '').split('\n').map(line => line.trim()).filter(Boolean).map(line => { const [name,...rest] = line.split('|'); return {name:(name || '').trim(), options:rest.join('|').split(',').map(value => value.trim()).filter(Boolean)}; }).filter(item => item.name),
        bigbox_startup_video:$('bigboxStartupVideo').value.trim(),
        bigbox_startup_video_loop:$('bigboxStartupVideoLoop')?.checked || false,
        bigbox_sounds_enabled:$('bigboxSoundsEnabled')?.checked !== false,
        bigbox_video_controls:$('bigboxVideoControls')?.checked !== false,
        bigbox_video_volume:(() => { const value = Number($('bigboxVideoVolume')?.value); return Number.isFinite(value) ? Math.min(1, Math.max(0, value)) : 0.8; })(),
        bigbox_video_backdrop:$('bigboxVideoBackdrop')?.checked || false,
        reader_theme:$('readerTheme')?.value || 'light',
        reader_spread:$('readerSpread')?.value || 'single',
        cover_model:$('coverModelSetting')?.value || 'box',
        model_rotation_lock:$('modelRotationLock')?.value || 'free',
        bigbox_shutdown_commands:$('bigboxShutdownCommands').value.split('\n').map(value => value.trim()).filter(Boolean),
        attract_mode_seconds:Number($('attractModeSeconds').value || $('screensaverSeconds').value || 90),
        tray_enabled:$('trayEnabled').checked,
        minimize_to_tray:$('minimizeToTray').checked,
        ludusavi_backup_path:$('ludusaviBackupPath')?.value.trim() || '',
        gamescope_preset:$('gamescopePreset')?.value || '',
        gamescope_custom_presets: collectGamescopePresets(),
        mangohud_enabled:$('mangohudEnabled')?.checked || false,
      };
    }
    async function refreshMemoriesStatus() {
      const statusEl = $('memoriesImportStatus');
      if (!statusEl) return;
      try {
        const status = await api('/api/v2/memories/status');
        statusEl.textContent = t('settings.memories_status', {imported: status.memories || 0, unassigned: status.unassigned || 0});
      } catch (error) { statusEl.textContent = ''; }
    }
    async function refreshIntegrationTokens() {
      const container = $('integrationTokenRows');
      if (!container) return;
      let tokens = {};
      try { tokens = (await api('/api/v2/integration-tokens')).tokens || {}; } catch (error) { tokens = {}; }
      const providers = ['igdb', 'screenscraper', 'steamgriddb', 'gameyfin', 'retroachievements'];
      container.innerHTML = providers.map(provider => `<div class="extras"><label class="field"><span>${provider}</span><input type="password" data-integration-token="${provider}" placeholder="${tokens[provider] ? `Saved ${escapeHtml(tokens[provider])}` : 'Not configured'}"></label><button type="button" class="icon-button" data-save-token="${provider}">Save</button>${tokens[provider] ? `<button type="button" class="icon-button" data-remove-token="${provider}">Remove</button>` : ''}</div>`).join('');
      container.querySelectorAll('[data-save-token]').forEach(button => {
        button.onclick = async () => {
          const provider = button.dataset.saveToken;
          const input = container.querySelector(`[data-integration-token="${provider}"]`);
          if (!input.value.trim()) { notify(t('notify.app.token_enter')); return; }
          try { await api('/api/v2/integration-tokens', { method: 'POST', body: JSON.stringify({ provider, token: input.value.trim() }) }); input.value = ''; await refreshIntegrationTokens(); notify(t('notify.app.token_saved', {provider})); }
          catch (error) { notify(error.message); }
        };
      });
      container.querySelectorAll('[data-remove-token]').forEach(button => {
        button.onclick = async () => {
          try { await api('/api/v2/integration-tokens/remove', { method: 'POST', body: JSON.stringify({ provider: button.dataset.removeToken }) }); await refreshIntegrationTokens(); notify(t('notify.app.token_removed')); }
          catch (error) { notify(error.message); }
        };
      });
    }

    async function refreshSteamStatus() {
      const status = $('steamStatus');
      if (!status) return;
      try {
        const result = await api('/api/v2/integrations/steam');
        status.textContent = result.configured ? `Configured · Steam ID ${result.steam_id}` : 'Not configured';
        if ($('steamId') && result.steam_id) $('steamId').value = result.steam_id;
      } catch (error) { status.textContent = error.message; }
    }

    async function saveEmumoviesSettings() {
      const username = $('emumoviesUsername').value.trim();
      const password = $('emumoviesPassword').value;
      if (!username || !password) return;
      await api('/api/emumovies/settings',{method:'POST',body:JSON.stringify({username,password})});
    }
    let shuttingDown = false;
    async function gracefulShutdown(force = false) {
      if (shuttingDown) return;
      shuttingDown = true;
      $('shutdownOverlay').hidden = false;
      $('shutdownMessage').textContent = force ? 'Force closing running games...' : 'Closing running games before exit...';
      try { await api('/api/v2/shutdown',{method:'POST',body:JSON.stringify({force})}); } catch(error) {}
      $('shutdownMessage').textContent = 'Running shutdown applications...';
      window.close();
    }
    // Settings > About: answers "where is my stuff" and "why is this a browser tab" from the host report.
    function renderAbout() {
      const set = (id, value) => { const el = $(id); if (el) el.textContent = value; };
      set('aboutVersion', nativeCaps.version || '');
      set('aboutPlatform', { win32: 'Windows', linux: 'Linux', darwin: 'macOS' }[nativeCaps.platform] || nativeCaps.platform || '');
      set('aboutDataDir', nativeCaps.data_dir || '');
      set('aboutHost', nativeCaps.webview ? t('settings.about_host_native') : t('settings.about_host_browser'));
      renderAboutVersion();
    }
    async function renderAboutVersion() {
      const set = (id, value) => { const el = $(id); if (el) el.textContent = value; };
      try {
        const version = await api('/api/v2/version');
        set('aboutStateSchema', String(version.state_schema));
        set('aboutApiVersion', String(version.api_version));
        set('aboutPluginApi', String(version.plugin_api_version));
        set('aboutBackupFormat', String(version.backup_format));
      } catch (error) {
        set('aboutStateSchema', error.message);
      }
    }

    async function renderSettingsPlugins() {
      const container = $('settingsPluginForms');
      if (!container) return;
      container.innerHTML = '<p class="description">Loading plugin settings…</p>';
      try {
        const result = await api('/api/plugins');
        const plugins = (result.plugins || []).filter(plugin => plugin.valid && plugin.enabled && plugin.settings && Object.keys(plugin.settings.properties || {}).length);
        if (!plugins.length) {
          container.innerHTML = '<p class="description">No enabled plugins declare settings. Install or enable one in the Plugins dialog.</p>';
          return;
        }
        const sections = await Promise.all(plugins.map(async plugin => ({
          plugin,
          data: await api(`/api/v2/plugins/settings?id=${encodeURIComponent(plugin.id)}`),
        })));
        container.innerHTML = sections.map(({ plugin }, index) => `<fieldset class="field wide" data-plugin-settings-section="${escapeHtml(plugin.id)}"><legend>${escapeHtml(plugin.name)} · ${escapeHtml(plugin.version || '')}</legend><div data-plugin-settings-host="${index}"></div></fieldset>`).join('');
        sections.forEach(({ plugin, data }, index) => {
          const host = container.querySelector(`[data-plugin-settings-host="${index}"]`);
          renderPluginSettings(host, data.schema, data.values || {}, {
            pluginName: plugin.name,
            idPrefix: plugin.id,
            saveLabel: t('plugins.settings_save'),
            onSave: async (values, form) => {
              try {
                const clear_secrets = [...form.querySelectorAll('[data-plugin-clear-secret]:checked')].map(input => input.dataset.pluginClearSecret);
                await api('/api/v2/plugins/settings', { method: 'POST', body: JSON.stringify({ id: plugin.id, values, clear_secrets }) });
                notify(t('plugins.settings_saved'));
              } catch (error) { notify(error.message); }
            },
          });
        });
      } catch (error) {
        container.innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
      }
    }
    let importProgressPollTimer = 0;
    let importProgressState = null;
    let importProgressWasActive = false;
    let importEventsSubscribed = false;
    let libraryResetDialog = null;

    function stopImportProgressPolling() {
      if (importProgressPollTimer) {
        clearInterval(importProgressPollTimer);
        importProgressPollTimer = 0;
      }
    }

    function startImportProgressPolling() {
      if (importProgressPollTimer || !$('settingsDialog')?.open) return;
      importProgressPollTimer = setInterval(() => {
        if (!$('settingsDialog')?.open) {
          stopImportProgressPolling();
          return;
        }
        refreshImportProgress();
      }, 1000);
    }

    function importStateLabel(snap) {
      const state = String(snap?.state || 'idle').toLowerCase();
      if (snap?.active || state === 'running') return t('settings.import_state_running');
      if (state === 'queued') return t('settings.import_state_queued');
      if (state === 'succeeded' || state === 'done') return t('settings.import_state_done');
      if (state === 'cancelled') return t('settings.import_state_cancelled');
      if (state === 'failed' || state === 'error') return t('settings.import_state_failed');
      return t('settings.import_state_idle');
    }

    function importStateBadgeClass(snap) {
      const state = String(snap?.state || '').toLowerCase();
      if (snap?.active || state === 'running' || state === 'queued') return 'activity-badge-active';
      if (state === 'succeeded' || state === 'done') return 'activity-badge-done';
      if (state === 'failed' || state === 'error') return 'activity-badge-error';
      return 'activity-badge-cancelled';
    }

    function renderImportProgress(snap) {
      if (!snap || typeof snap !== 'object') return;
      importProgressState = snap;
      const active = Boolean(snap.active);
      const stateEl = $('importProgressState');
      if (stateEl) {
        stateEl.textContent = importStateLabel(snap);
        stateEl.className = `activity-badge ${importStateBadgeClass(snap)}`;
      }
      const cancelBtn = $('importProgressCancel');
      if (cancelBtn) {
        cancelBtn.hidden = !active || !snap.job_id;
        cancelBtn.disabled = false;
      }
      const total = Number(snap.total) || 0;
      const current = Number(snap.current) || 0;
      const done = !active && ['done', 'succeeded'].includes(String(snap.state || '').toLowerCase());
      const bar = $('importProgressBar');
      if (bar) {
        const indeterminate = active && total <= 0;
        const pct = total > 0 ? Math.min(100, Math.max(0, Math.round((current / total) * 100))) : (done ? 100 : (indeterminate ? 35 : 0));
        bar.classList.toggle('is-indeterminate', indeterminate);
        bar.style.setProperty('--progress', `${pct}%`);
        if (indeterminate) {
          bar.removeAttribute('aria-valuenow');
          bar.removeAttribute('aria-valuetext');
        } else {
          bar.setAttribute('aria-valuenow', String(pct));
          bar.setAttribute('aria-valuetext', total > 0 ? `${Math.min(current, total)}/${total}` : `${pct}%`);
        }
      }
      const phaseEl = $('importProgressPhase');
      if (phaseEl) {
        phaseEl.textContent = snap.phase ? String(snap.phase) : (active ? t('settings.import_state_running') : t('settings.import_state_idle'));
      }
      const titleEl = $('importProgressCurrentTitle');
      if (titleEl) {
        const title = String(snap.current_title || '').trim();
        titleEl.hidden = !title;
        titleEl.textContent = title ? t('settings.import_current_item', { item: title }) : '';
      }
      const sourceEl = $('importProgressSourcePath');
      if (sourceEl) {
        const src = String(snap.source_path || '').trim();
        sourceEl.hidden = !src;
        sourceEl.textContent = src ? t('settings.import_source_path', { path: src }) : '';
      }
      const pathEl = $('importProgressCurrentPath');
      if (pathEl) {
        const curr = String(snap.current_path || '').trim();
        pathEl.hidden = !curr;
        pathEl.textContent = curr ? t('settings.import_current_path', { path: curr }) : '';
      }
      const pending = Array.isArray(snap.pending_relinks) ? snap.pending_relinks : [];
      const ambiguous = Array.isArray(snap.ambiguous_relinks) ? snap.ambiguous_relinks : [];
      const reviewCount = pending.length + ambiguous.length || Number(snap.ambiguous) || 0;
      const setText = (id, value) => { const el = $(id); if (el) el.textContent = String(value); };
      setText('importCountTotal', total > 0 ? `${Math.min(current, total)} / ${total}` : current);
      setText('importCountAdded', Number(snap.added) || 0);
      setText('importCountRelinked', Number(snap.relinked) || 0);
      setText('importCountSkipped', Number(snap.skipped) || 0);
      setText('importCountReview', reviewCount);
      setText('importCountErrors', Number(snap.errors) || 0);

      const reviewWrap = $('importRelinkReview');
      const reviewList = $('importRelinkList');
      if (reviewWrap && reviewList) {
        const hasReview = pending.length > 0 || ambiguous.length > 0;
        reviewWrap.hidden = !hasReview;
        if (hasReview) {
          const pendingHtml = pending.map(item => `<label class="import-relink-row"><input type="checkbox" checked data-relink-game-id="${escapeHtml(String(item.game_id || ''))}" data-relink-new-path="${escapeHtml(String(item.new_path || ''))}"><span class="repair-row-main"><strong>${escapeHtml(item.title || item.filename || '')}</strong><small>${escapeHtml(item.platform || '')}</small><small class="repair-from">${escapeHtml(item.old_path || '')} → ${escapeHtml(item.new_path || '')}</small></span></label>`).join('');
          const ambiguousHtml = ambiguous.map(item => {
            const opts = (item.matches || []).map(match => `<option value="${escapeHtml(String(match.game_id ?? match.id ?? ''))}">${escapeHtml(match.title || '')} — ${escapeHtml(match.old_path || '')}${match.platform ? ` (${escapeHtml(match.platform)})` : ''}</option>`).join('');
            return `<div class="import-relink-row import-relink-ambiguous"><span class="repair-row-main"><strong>${escapeHtml(item.filename || item.new_path || '')}</strong><small>${escapeHtml(item.platform || '')}</small><small class="repair-from">${escapeHtml(item.new_path || '')}</small><select class="import-relink-select" data-relink-ambiguous-new-path="${escapeHtml(String(item.new_path || ''))}" aria-label="${escapeHtml(t('settings.relink_choose_match', { file: item.filename || item.new_path || '' }))}"><option value="">${escapeHtml(t('repair.skip_option'))}</option>${opts}</select></span></div>`;
          }).join('');
          reviewList.innerHTML = pendingHtml + ambiguousHtml;
        } else {
          reviewList.innerHTML = '';
        }
      }
      if (active) startImportProgressPolling();
      else stopImportProgressPolling();
      if (importProgressWasActive && !active) {
        refresh().catch(() => {});
      }
      importProgressWasActive = active;
    }

    async function refreshImportProgress() {
      try {
        const snap = await api('/api/v2/import/progress');
        renderImportProgress(snap);
      } catch {
        stopImportProgressPolling();
      }
    }

    function initImportProgressEvents() {
      if (importEventsSubscribed) return;
      importEventsSubscribed = true;
      subscribe(['job.progress', 'job.finished'], event => {
        let payload;
        try { payload = JSON.parse(event.data); } catch { return; }
        if (!payload || payload.type !== 'import.scan') return;
        const active = event.type === 'job.progress' && !['done', 'succeeded', 'failed', 'error', 'cancelled'].includes(String(payload.state || '').toLowerCase());
        const clean = {};
        for (const [k, v] of Object.entries(payload)) {
          if (v !== null && v !== undefined) clean[k] = v;
        }
        renderImportProgress({ ...(importProgressState || {}), ...clean, active });
        if (event.type === 'job.finished') refreshImportProgress();
      });
    }

    async function applyImportRelinks() {
      const selections = [];
      document.querySelectorAll('#importRelinkList [data-relink-game-id]:checked').forEach(input => {
        if (input.dataset.relinkGameId && input.dataset.relinkNewPath) {
          selections.push({ game_id: input.dataset.relinkGameId, new_path: input.dataset.relinkNewPath });
        }
      });
      document.querySelectorAll('#importRelinkList [data-relink-ambiguous-new-path]').forEach(select => {
        if (select.value && select.dataset.relinkAmbiguousNewPath) {
          selections.push({ game_id: select.value, new_path: select.dataset.relinkAmbiguousNewPath });
        }
      });
      if (!selections.length) return;
      const btn = $('importRelinkApply');
      if (btn) btn.disabled = true;
      try {
        const result = await api('/api/v2/import/relink', { method: 'POST', body: JSON.stringify({ selections }) });
        notify('success', t('notify.settings.relinked_selected', { count: Number(result.relinked) || 0 }));
        await refresh();
        await refreshImportProgress();
      } catch (error) {
        notify('error', error.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function cancelActiveImportJob() {
      const jobId = importProgressState?.job_id;
      if (!jobId) return;
      const btn = $('importProgressCancel');
      if (btn) btn.disabled = true;
      try {
        await api('/api/v2/jobs/cancel', { method: 'POST', body: JSON.stringify({ job_id: jobId }) });
        notify(t('notify.activity.cancel_requested'));
        await refreshImportProgress();
      } catch (error) {
        notify('error', error.message);
        if (btn) btn.disabled = false;
      }
    }

    function openLibraryResetDialog({ redoImports = false } = {}) {
      if (!libraryResetDialog) {
        libraryResetDialog = document.createElement('dialog');
        libraryResetDialog.id = 'libraryResetDialog';
        libraryResetDialog.className = 'detail-dialog confirm-dialog';
        libraryResetDialog.setAttribute('aria-modal', 'true');
        libraryResetDialog.setAttribute('aria-labelledby', 'libraryResetTitle');
        document.body.appendChild(libraryResetDialog);
        libraryResetDialog.addEventListener('cancel', event => {
          event.preventDefault();
          closeDialog(libraryResetDialog);
        });
      }
      const title = t(redoImports ? 'settings.reset_redo_title' : 'settings.reset_only_title');
      const bodyText = t(redoImports ? 'settings.reset_redo_message' : 'settings.reset_only_message');
      const confirmLabel = t(redoImports ? 'settings.reset_redo_imports' : 'settings.reset_library_only');
      libraryResetDialog.innerHTML = `<div class="dialog-head"><h2 id="libraryResetTitle">${escapeHtml(title)}</h2><button type="button" class="icon-button" data-reset-close aria-label="${escapeHtml(t('common.close'))}">×</button></div>
        <div class="form-grid">
          <p class="wide description">${escapeHtml(bodyText)}</p>
          <div class="wide reset-confirm-options">
            <label class="check"><input type="checkbox" id="resetCreateBackup" checked><span>${escapeHtml(t('settings.reset_create_backup'))}</span></label>
            <label class="check"><input type="checkbox" id="resetDeleteMedia"><span>${escapeHtml(t('settings.reset_delete_media'))}</span></label>
          </div>
        </div>
        <div class="dialog-actions">
          <button type="button" class="icon-button" data-reset-close>${escapeHtml(t('common.cancel'))}</button>
          <button type="button" class="icon-button danger-button" id="confirmLibraryReset">${escapeHtml(confirmLabel)}</button>
        </div>`;
      libraryResetDialog.querySelectorAll('[data-reset-close]').forEach(btn => {
        btn.onclick = () => closeDialog(libraryResetDialog);
      });
      $('confirmLibraryReset').onclick = async () => {
        const confirmBtn = $('confirmLibraryReset');
        if (confirmBtn) confirmBtn.disabled = true;
        const createBackup = Boolean($('resetCreateBackup')?.checked);
        const deleteMedia = Boolean($('resetDeleteMedia')?.checked);
        try {
          const result = await api('/api/v2/library/reset', {
            method: 'POST',
            body: JSON.stringify({ confirm: true, create_backup: createBackup, delete_media: deleteMedia, redo_imports: redoImports }),
          });
          closeDialog(libraryResetDialog);
          AppState.selectedId = null;
          await refresh();
          const backupSuffix = result.backup_path ? ` · ${t('notify.settings.reset_backup', { path: result.backup_path })}` : '';
          notify(t('notify.settings.reset_done', { count: Number(result.removed) || 0 }) + backupSuffix);
          if (redoImports && result.job_id) {
            showSettingsCategory('imports');
            renderImportProgress({
              active: true,
              job_id: result.job_id,
              mode: 'redo_all',
              state: 'queued',
              phase: 'scanning',
              source_path: (result.sources_queued || [])[0] || '',
              current_path: '',
              current_title: '',
              current: 0,
              total: 0,
              added: 0,
              relinked: 0,
              skipped: 0,
              ambiguous: 0,
              errors: 0,
              sources: result.sources_queued || [],
              relinked_items: [],
              pending_relinks: [],
              ambiguous_relinks: [],
            });
            $('importProgressPanel')?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
            refreshImportProgress();
          }
        } catch (error) {
          notify('error', error.message);
          if (confirmBtn) confirmBtn.disabled = false;
        }
      };
      if (!libraryResetDialog.open) openDialog(libraryResetDialog);
    }

    function bindImportControls() {
      initImportProgressEvents();
      if ($('importProgressCancel')) $('importProgressCancel').onclick = cancelActiveImportJob;
      if ($('importRelinkApply')) $('importRelinkApply').onclick = applyImportRelinks;
      if ($('openRepairFromImports')) $('openRepairFromImports').onclick = () => openRepairWizard();
      if ($('openDuplicatesFromImports')) $('openDuplicatesFromImports').onclick = () => openDuplicatesDialog();
      if ($('resetRedoImports')) $('resetRedoImports').onclick = () => openLibraryResetDialog({ redoImports: true });
      if ($('resetLibraryOnly')) $('resetLibraryOnly').onclick = () => openLibraryResetDialog({ redoImports: false });
    }

    document.addEventListener('app:open-import-review', async () => {
      if (!$('settingsDialog')?.open) await openSettings();
      showSettingsCategory('imports');
      await refreshImportProgress();
      $('importProgressPanel')?.scrollIntoView({ behavior: 'auto', block: 'nearest' });
    });

    async function openSettings() {
      try {
        AppState.appSettings = await api('/api/settings');
        renderAbout();
        $('watchFolders').value = AppState.appSettings.watch_folders.join('\n');
        if ($('inspectArchivesOnImport')) $('inspectArchivesOnImport').checked = AppState.appSettings.inspect_archives_on_import !== false;
        if ($('relinkMovedOnImport')) $('relinkMovedOnImport').value = ['auto', 'ask', 'off'].includes(AppState.appSettings.relink_moved_on_import) ? AppState.appSettings.relink_moved_on_import : 'auto';
        if ($('libraryMoveSource')) $('libraryMoveSource').value = AppState.appSettings.library_root || '';
        if ($('memoriesImportEnabled')) $('memoriesImportEnabled').checked = Boolean(AppState.appSettings.memories_import_enabled);
        if ($('memoriesImportRoots')) $('memoriesImportRoots').value = (AppState.appSettings.memories_import_roots || []).join('\n');
        refreshIntegrationTokens();
        refreshSteamStatus();
        refreshMemoriesStatus();
        if ($('steamgridEnabled')) $('steamgridEnabled').checked = AppState.appSettings.steamgrid_enabled !== false;
        if ($('steamgridStatus')) $('steamgridStatus').textContent = AppState.appSettings.steamgrid_key_configured ? t('settings.steamgrid_key_present') : t('settings.steamgrid_key_missing');
        $('cloudFolder').value = AppState.appSettings.cloud_folder || '';
        if ($('librarySyncEnabled')) $('librarySyncEnabled').checked = AppState.appSettings.library_sync_enabled === true;
        if ($('librarySyncStatus')) $('librarySyncStatus').textContent = '';
        if ($('librarySyncPreviewResults')) { $('librarySyncPreviewResults').hidden = true; $('librarySyncPreviewResults').innerHTML = ''; }
        if ($('librarySyncConflicts')) { $('librarySyncConflicts').hidden = true; $('librarySyncConflicts').innerHTML = ''; }
        const cloudLabel = AppState.appSettings.cloud_sync_beta ? 'Statistics sync (beta)' : 'Statistics sync';
        const cloudLast = AppState.appSettings.last_cloud_sync
          ? `Last synced ${AppState.appSettings.last_cloud_sync.replace('T', ' ')}`
          : (AppState.appSettings.last_cloud_sync_error ? `Last sync failed: ${AppState.appSettings.last_cloud_sync_error}` : 'Not synced yet');
        $('cloudStatus').textContent = `${cloudLabel} · ${cloudLast}`;
        $('screensaverSeconds').value = AppState.appSettings.screensaver_seconds;
        $('startupCommands').value = (AppState.appSettings.startup_commands || []).join('\n');
        $('shutdownCommands').value = (AppState.appSettings.shutdown_commands || []).join('\n');
        $('defaultImageGroup').value = AppState.appSettings.image_group || 'cover';
        const visibleBadges = new Set(AppState.appSettings.badge_visibility || defaultBadges);
        document.querySelectorAll('[data-badge-setting]').forEach(input => input.checked = visibleBadges.has(input.dataset.badgeSetting));
        $('trackSessionHistory').checked = AppState.appSettings.track_session_history !== false;
        $('sessionRecapEnabled').checked = AppState.appSettings.session_recap_enabled !== false;
        if ($('quickResumeEnabled')) $('quickResumeEnabled').checked = AppState.appSettings.quick_resume_enabled !== false;
        if ($('momentsAutocapture')) $('momentsAutocapture').checked = AppState.appSettings.moments_autocapture !== false;
        if ($('stateRetention')) $('stateRetention').value = AppState.appSettings.state_retention ?? 1;
        $('raHardcore').checked = Boolean(AppState.appSettings.ra_hardcore);
        $('saveManagementEnabled').checked = AppState.appSettings.save_management_enabled !== false;
        if ($('saveVaultEnabled')) $('saveVaultEnabled').checked = AppState.appSettings.save_vault_enabled !== false;
        if ($('saveVaultKeep')) $('saveVaultKeep').value = AppState.appSettings.save_vault_keep ?? 5;
        if ($('saveVaultOnClose')) $('saveVaultOnClose').checked = Boolean(AppState.appSettings.save_vault_on_close);
        if ($('saveVaultAutoDays')) $('saveVaultAutoDays').value = AppState.appSettings.save_vault_auto_days ?? 0;
        $('backupOnClose').checked = Boolean(AppState.appSettings.backup_on_close);
        $('backupAutoEnabled').checked = Boolean(AppState.appSettings.backup_auto_enabled);
        $('backupAutoKeep').value = AppState.appSettings.backup_auto_keep ?? 4;
        if ($('healthRescanCadence')) $('healthRescanCadence').value = AppState.appSettings.health_rescan || 'weekly';
        const lastAuto = AppState.appSettings.last_auto_backup || '';
        if ($('lastAutoBackupLine')) {
          $('lastAutoBackupLine').hidden = !lastAuto;
          if (lastAuto) $('lastAutoBackupLine').textContent = `Last automatic backup: ${lastAuto.replace('T', ' ')}`;
        }
        $('progressAutomationEnabled').checked = Boolean(AppState.appSettings.progress_automation_enabled);
        $('progressAutomationMinutes').value = AppState.appSettings.progress_automation_play_minutes ?? 30;
        $('progressAutomationIdleDays').value = AppState.appSettings.progress_automation_idle_days ?? 30;
        // An empty whitelist here would be saved as progress_values: [] and wipe the
        // stored list, so fall back to the server default before rendering it.
        if ($('progressValues')) $('progressValues').value = (AppState.appSettings.progress_values || ['Unplayed','Playing','Paused','Beaten','Completed','Mastered','Abandoned']).join(', ');
        if ($('progressOnFirstPlay')) $('progressOnFirstPlay').value = AppState.appSettings.progress_on_first_play ?? 'Playing';
        if ($('backlogProgressSuggest')) $('backlogProgressSuggest').checked = AppState.appSettings.backlog_progress_suggest !== false;
        if ($('trackingMode')) $('trackingMode').value = AppState.appSettings.tracking_mode || 'default';
        if ($('trackingDelay')) $('trackingDelay').value = AppState.appSettings.tracking_delay ?? 0;
        if ($('trackingFrequency')) $('trackingFrequency').value = AppState.appSettings.tracking_frequency ?? 2;
        if ($('applyPerf')) $('applyPerf').value = AppState.appSettings.apply_perf || 'auto';
        if ($('autoCloseStoreClients')) $('autoCloseStoreClients').checked = Boolean(AppState.appSettings.auto_close_store_clients);
        $('saveBackupLimit').value = AppState.appSettings.save_backup_limit ?? 10;
        if ($('mediaManifestEnabled')) $('mediaManifestEnabled').checked = AppState.appSettings.media_manifest_enabled !== false;
        $('mediaDownloadLimit').value = AppState.appSettings.media_download_limit ?? 0;
        $('mediaDownloadLimitPerGroup').value = AppState.appSettings.media_download_limit_per_group ?? 0;
        $('metadataProviderPriority').value = (AppState.appSettings.metadata_provider_priority || []).join(', ');
        $('pluginMetadataPriority').checked = Boolean(AppState.appSettings.plugin_metadata_priority);
        $('autoImportMediaTypes').value = (AppState.appSettings.auto_import_media_types || ['cover','background','screenshots']).join(', ');
        $('regionPriority').value = (AppState.appSettings.region_priority || ['North America','World','Europe','Japan']).join(', ');
        $('libraryMusic').value = AppState.appSettings.library_music || '';
        $('videoBgmMix').checked = Boolean(AppState.appSettings.video_bgm_mix);
        $('bigBoxMode').value = AppState.appSettings.bigbox_mode || 'stage';
        $('bigBoxStartAtLaunch').checked = Boolean(AppState.appSettings.bigbox_start_at_launch);
        $('showPlaylistActions').checked = AppState.appSettings.show_playlist_actions !== false;
        $('dynamicPlayButton').checked = AppState.appSettings.dynamic_play_button !== false;
        $('showInsights').checked = AppState.appSettings.show_insights !== false;
        $('showLaunchBadges').checked = AppState.appSettings.show_launch_badges !== false;
        if ($('moodMatchEnabled')) $('moodMatchEnabled').checked = Boolean(AppState.appSettings.mood_match_enabled);
        if ($('moodMatchBigbox')) $('moodMatchBigbox').checked = Boolean(AppState.appSettings.mood_match_bigbox);
        { const hiddenSections = new Set(AppState.appSettings.hidden_sidebar_sections || []);
          document.querySelectorAll('[data-hide-section]').forEach(input => { input.checked = hiddenSections.has(input.dataset.hideSection); }); }
        renderSidebarOrder();
        renderKeyboardMap();
        controllerMappingInputs().forEach(input => {
          input.dataset.previous = input.value;
          input.onchange = async () => {
            if (await validateControllerMap()) input.dataset.previous = input.value;
          };
        });
        keyboardMappingInputs().forEach(input => {
          input.onkeydown = event => {
            if (event.key === 'Tab') return;
            event.preventDefault();
            if (['Control', 'Alt', 'Shift'].includes(event.key)) return;
            if (event.key === '+') return; // '+' separates modifiers in the stored spec.
            const parts = [];
            if (event.ctrlKey) parts.push('Ctrl');
            if (event.altKey) parts.push('Alt');
            if (event.shiftKey) parts.push('Shift');
            const key = event.key === ' ' ? 'Space' : event.key;
            parts.push(key);
            input.value = parts.join('+');
            validateKeyboardMap();
          };
          input.oninput = () => validateKeyboardMap();
        });
        if ($('pointerNavEnabled')) $('pointerNavEnabled').value = AppState.appSettings.pointer_nav_enabled === false ? 'off' : 'on';
        if ($('mouseWheelNav')) $('mouseWheelNav').value = AppState.appSettings.mouse_wheel_nav === false ? 'off' : 'on';
        if ($('spinnerSensitivity')) $('spinnerSensitivity').value = AppState.appSettings.spinner_sensitivity ?? 6;
        if ($('bigBoxWheelSpeed')) $('bigBoxWheelSpeed').value = AppState.appSettings.bigbox_wheel_speed ?? 1;
        if ($('bigBoxBackHold')) $('bigBoxBackHold').value = AppState.appSettings.bigbox_back_hold_seconds ?? 0.8;
        if ($('batteryIndicator')) $('batteryIndicator').checked = AppState.appSettings.battery_indicator !== false;
        if ($('bigBoxHiddenPlatforms')) $('bigBoxHiddenPlatforms').value = (AppState.appSettings.bigbox_hidden_platforms || []).join(', ');
        if ($('bigBoxHiddenCategories')) $('bigBoxHiddenCategories').value = (AppState.appSettings.bigbox_hidden_categories || []).join(', ');
        if ($('bigBoxHiddenPlaylists')) $('bigBoxHiddenPlaylists').value = (AppState.appSettings.bigbox_hidden_playlists || []).join(', ');
        $('obsAutoAttach').checked = AppState.appSettings.obs_auto_attach !== false;
        $('obsRecordingPath').value = AppState.appSettings.obs_recording_path || '';
        if ($('obsReplayEnabled')) $('obsReplayEnabled').checked = AppState.appSettings.obs_replay_enabled === true;
        if ($('obsWebsocketUrl')) $('obsWebsocketUrl').value = AppState.appSettings.obs_websocket_url || '';
        if ($('householdStatsSharing')) $('householdStatsSharing').checked = AppState.appSettings.household_stats_sharing === true;
        if ($('dealsEnabled')) $('dealsEnabled').checked = AppState.appSettings.deals_enabled === true;
        if ($('dealsPollHours')) $('dealsPollHours').value = AppState.appSettings.deals_poll_hours ?? 168;
        if ($('dealsMinDropPct')) $('dealsMinDropPct').value = AppState.appSettings.deals_min_drop_pct ?? 10;
        if ($('dealsStoreCc')) $('dealsStoreCc').value = AppState.appSettings.deals_store_cc || 'us';
        if ($('museumKioskEnabled')) $('museumKioskEnabled').checked = AppState.appSettings.museum_kiosk_enabled === true;
        if ($('museumKioskPin')) $('museumKioskPin').value = '';
        $('localeSetting').value = AppState.appSettings.locale || 'en';
        if ($('fontFamilySetting')) $('fontFamilySetting').value = AppState.appSettings.font_family || 'system';
        if ($('fontFamilySetting')) $('fontFamilySetting').onchange = event => {
          const settings = { ...AppState.appSettings, font_family: event.target.value };
          AppState.appSettings = settings;
          applyFontFamily(settings);
        };
        if ($('currencySetting')) $('currencySetting').value = AppState.appSettings.currency || 'USD';
        $('libraryViewSetting').value = AppState.appSettings.library_view || 'grid';
        if ($('groupingSetting')) $('groupingSetting').value = AppState.appSettings.cover_grouping || 'shape';
        $('customFieldDefs').value = (AppState.appSettings.custom_field_defs || []).map(item => `${item.name}|${(item.options || []).join(',')}`).join('\n');
        $('bigboxStartupVideo').value = AppState.appSettings.bigbox_startup_video || '';
        if ($('bigboxStartupVideoLoop')) $('bigboxStartupVideoLoop').checked = Boolean(AppState.appSettings.bigbox_startup_video_loop);
        if ($('bigboxSoundsEnabled')) $('bigboxSoundsEnabled').checked = AppState.appSettings.bigbox_sounds_enabled !== false;
        if ($('bigboxVideoControls')) $('bigboxVideoControls').checked = AppState.appSettings.bigbox_video_controls !== false;
        if ($('bigboxVideoVolume')) $('bigboxVideoVolume').value = AppState.appSettings.bigbox_video_volume ?? 0.8;
        if ($('bigboxVideoBackdrop')) $('bigboxVideoBackdrop').checked = AppState.appSettings.bigbox_video_backdrop === true;
        if ($('readerTheme')) $('readerTheme').value = AppState.appSettings.reader_theme || 'light';
        if ($('readerSpread')) $('readerSpread').value = AppState.appSettings.reader_spread || 'single';
        if ($('coverModelSetting')) $('coverModelSetting').value = AppState.appSettings.cover_model || 'box';
        if ($('modelRotationLock')) $('modelRotationLock').value = AppState.appSettings.model_rotation_lock || 'free';
        $('bigboxShutdownCommands').value = (AppState.appSettings.bigbox_shutdown_commands || []).join('\n');
        $('attractModeSeconds').value = AppState.appSettings.attract_mode_seconds ?? AppState.appSettings.screensaver_seconds ?? 90;
        $('trayEnabled').checked = Boolean(AppState.appSettings.tray_enabled);
        $('minimizeToTray').checked = Boolean(AppState.appSettings.minimize_to_tray);
        if ($('ludusaviBackupPath')) $('ludusaviBackupPath').value = AppState.appSettings.ludusavi_backup_path || '';
        // Gamescope presets (1.7.2): populate select from server-provided preset list
        const gsSelect = $('gamescopePreset');
        if (gsSelect) {
          const presets = AppState.appSettings.gamescope_presets || [];
          gsSelect.innerHTML = '<option value="">None</option>' + presets.map(([name, label]) => `<option value="${escapeHtml(name)}">${escapeHtml(label)}</option>`).join('');
          gsSelect.value = AppState.appSettings.gamescope_preset || '';
        }
        renderGamescopePresets(AppState.appSettings.gamescope_custom_presets || []);
        // MangoHud toggle (1.7.2)
        if ($('mangohudEnabled')) $('mangohudEnabled').checked = Boolean(AppState.appSettings.mangohud_enabled);
        $('mediaPackStatus').textContent = (AppState.appSettings.media_packs || []).filter(item => item.active).map(item => item.name).join(', ');
        $('viewToggleButton').textContent = (AppState.appSettings.library_view || 'grid') === 'list' ? 'Grid view' : 'List view';
        $('settingsSearch').value = '';
        await renderSettingsPlugins();
        bindImportControls();
        showSettingsCategory('library');
        bindSettingsBrowse();
        document.querySelectorAll('.settings-nav-item').forEach(button => {
          button.onclick = () => showSettingsCategory(button.dataset.settingsCategory);
        });
        filterSettings();
        const mapping = {...defaultControllerMap,...AppState.appSettings.controller_map};
        document.querySelectorAll('[data-controller]').forEach(input => input.value = mapping[input.dataset.controller]);
        if ($('controllerTypesSetting')) $('controllerTypesSetting').value = (AppState.appSettings.controller_types || []).map(item => `${item.id}|${item.name}|${item.kind || item.id}`).join('\n');
        controllerMappingInputs().forEach(input => { input.dataset.previous = input.value; });
        $('updateStatus').textContent = `OpenBox ${AppState.appSettings.version}${AppState.appSettings.appimage ? ' · AppImage' : ' · source checkout'}`;
        $('installUpdate').hidden = true;
        $('installDesktop').disabled = !AppState.appSettings.appimage;
        if (!$('settingsDialog').open) $('settingsDialog').showModal();
        requestAnimationFrame(() => $('settingsSearch')?.focus());
      } catch(error) { notify(error.message); }
    }
    async function openProfiles() {
      try {
        const [result,emulators,perf] = await Promise.all([api('/api/profiles'),api('/api/emulators'),api('/api/perf_profiles')]);
        $('profilesText').value = Object.entries(result.profiles).sort().map(([platform,command]) => `${platform} = ${command}`).join('\n');
        const detected = Object.entries(result.detected).filter(([platform]) => !result.profiles[platform]);
        $('detectedProfiles').innerHTML = detected.length ? `<button type="button" class="icon-button" id="useDetected">Add ${detected.length} detected profiles</button>` : '';
        if ($('useDetected')) $('useDetected').onclick = () => {
          // FE-91: the button offers "Add N detected profiles" but appended *every*
          // detected platform, so a profile the user had already customised was
          // overwritten by the detected command. Only the platforms the button
          // counted are added.
          const lines = detected.map(([platform,command]) => `${platform} = ${command}`).join('\n');
          $('profilesText').value = [$('profilesText').value, lines].filter(Boolean).join('\n');
        };
        perfDraft = Object.fromEntries(Object.entries(perf.perf_profiles || {}).map(([name,value]) => [name,{...value}]));
        const names = Object.keys(result.profiles).sort();
        $('perfProfiles').innerHTML = names.length
          ? names.map(name => {
              const entry = perfDraft[name] || {enabled:false,tdp_w:0,restore_tdp_w:0};
              return `<div class="perf-row wide"><span class="perf-name">${escapeHtml(name)}</span><label class="check"><input type="checkbox" data-perf-enabled="${escapeHtml(name)}" ${entry.enabled ? 'checked' : ''}> Enable TDP</label><label class="field"><span>Limit (W)</span><input type="number" min="0" max="60" step="0.5" data-perf-tdp="${escapeHtml(name)}" value="${entry.tdp_w || ''}"></label><label class="field"><span>Restore (W)</span><input type="number" min="0" max="60" step="0.5" data-perf-restore="${escapeHtml(name)}" value="${entry.restore_tdp_w || ''}"></label></div>`;
            }).join('')
          : '<p class="description wide">No emulator profiles yet. Add one above to set a TDP limit.</p>';
        document.querySelectorAll('[data-perf-enabled]').forEach(input => input.onchange = () => { const entry = perfDraft[input.dataset.perfEnabled] ||= {enabled:false,tdp_w:0,restore_tdp_w:0}; entry.enabled = input.checked; });
        document.querySelectorAll('[data-perf-tdp]').forEach(input => input.oninput = () => { const entry = perfDraft[input.dataset.perfTdp] ||= {enabled:false,tdp_w:0,restore_tdp_w:0}; entry.tdp_w = Number(input.value) || 0; });
        document.querySelectorAll('[data-perf-restore]').forEach(input => input.oninput = () => { const entry = perfDraft[input.dataset.perfRestore] ||= {enabled:false,tdp_w:0,restore_tdp_w:0}; entry.restore_tdp_w = Number(input.value) || 0; });
        renderEmulators(emulators.emulators);
        // Health pass: BIOS SHA1 / firmware / core drift via ?health=1
        try {
          const health = await api('/api/v2/emulators/registry?health=1');
          renderRegistryHealth(health.adapters || []);
        } catch (e) { /* health best-effort */ }
        $('profilesDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    function renderRegistryHealth(adapters) {
      const catalog = $('emulatorCatalog');
      if (!catalog) return;
      let container = document.getElementById('emulatorHealth');
      if (!container) {
        container = document.createElement('div');
        container.id = 'emulatorHealth';
        container.className = 'emulator-health';
        catalog.parentNode.insertBefore(container, catalog.nextSibling);
      }
      if (!adapters.length) { container.innerHTML = ''; return; }
      const rows = adapters.slice(0, 8).map(a => {
        const mark = (ok, label) => `<span class="${ok ? 'emulator-health-ok' : 'emulator-health-missing'}">${label} ${ok ? '✓' : '✗'}</span>`;
        const bios = mark(a.bios_ok, 'BIOS');
        const firm = mark(a.firmware_ok, 'FW');
        const core = mark(a.core_ok, 'Core');
        let fixBtn = '';
        // Only actions that work get a button. A missing core or firmware file
        // is stated; the Launch Readiness list names the file and the fix.
        if (!a.bios_ok && a.bios_path) {
          fixBtn = `<button type="button" class="icon-button emulator-health-fix" data-bios-path="${escapeHtml(a.bios_path)}">Show BIOS folder</button>`;
        } else if (!a.core_ok && a.core_path) {
          fixBtn = `<span class="description">Core missing: ${escapeHtml(a.core_path)}</span>`;
        } else if (!a.firmware_ok) {
          fixBtn = `<span class="description">Firmware files are missing.</span>`;
        }
        return `<div class="emulator-health-row"><div><strong>${escapeHtml(a.label)}</strong> <small>${escapeHtml(a.platform)}</small><div class="health-badges emulator-health-badges">${bios} ${firm} ${core}</div></div><div>${fixBtn}</div></div>`;
      }).join('');
      container.innerHTML = `<div class="section-title">Emulator Health <small class="emulator-health-hint">BIOS SHA1 / firmware / core drift</small></div>${rows}`;
      container.querySelectorAll('[data-bios-path]').forEach(btn => btn.onclick = async () => {
        const p = btn.dataset.biosPath;
        if (!p) return;
        // Reveal the folder where the host can; otherwise say where the file belongs.
        if (!(await nativeReveal(p))) notify(t('notify.settings.bios_expected', {path: p}));
      });
    }
    const EMULATOR_SETTINGS_IDS = {'org.mamedev.MAME': 'mame', 'org.libretro.RetroArch': 'retroarch'};
    let emulatorSettingsDraft = null;
    function sameEmulatorValues(a, b) {
      const keys = new Set([...Object.keys(a || {}), ...Object.keys(b || {})]);
      for (const key of keys) {
        if (JSON.stringify(a?.[key] ?? null) !== JSON.stringify(b?.[key] ?? null)) return false;
      }
      return true;
    }
    // FE-92: fold what the visible platform shows back into the draft, keeping
    // only the keys that genuinely override the global defaults.
    function stashEmulatorPlatform() {
      const draft = emulatorSettingsDraft;
      if (!draft) return;
      const values = readEmulatorSettingsValues();
      if (draft.platform === 'global') { draft.global = values; return; }
      const overrides = {};
      for (const [key, value] of Object.entries(values)) {
        if (String(value) !== String(draft.global?.[key] ?? '')) overrides[key] = value;
      }
      draft.platforms[draft.platform] = overrides;
    }
    // FE-92: every platform the dialog has edits for, not just the visible one.
    function emulatorDirtyPlatforms() {
      const draft = emulatorSettingsDraft;
      if (!draft) return [];
      const names = new Set([
        'global',
        draft.platform || 'global',
        ...Object.keys(draft.platforms || {}),
        ...Object.keys(draft.original?.platforms || {}),
      ]);
      const dirty = [];
      for (const name of names) {
        const before = name === 'global' ? draft.original?.global : draft.original?.platforms?.[name];
        const after = name === 'global' ? draft.global : draft.platforms?.[name];
        if (!sameEmulatorValues(before, after)) dirty.push(name);
      }
      // The visible platform is always written so toggle-only edits still land.
      if (!dirty.includes(draft.platform || 'global')) dirty.push(draft.platform || 'global');
      return dirty;
    }
    function renderEmulatorSettings() {
      if (!emulatorSettingsDraft) return;
      const { entry, platform } = emulatorSettingsDraft;
      const schema = entry.schema || { fields: {} };
      const overrides = emulatorSettingsDraft.platforms[platform] || {};
      const values = platform === 'global' ? emulatorSettingsDraft.global : { ...emulatorSettingsDraft.global, ...overrides };
      const platformNames = [...new Set([
        ...Object.keys(schema.platforms || {}),
        ...Object.keys(emulatorSettingsDraft.platforms),
        ...(AppState.games || []).map(game => game.platform).filter(Boolean),
        ...Object.keys(AppState.appSettings?.platform_categories || {}),
      ])].sort((a, b) => a.localeCompare(b));
      const fields = Object.entries(schema.fields || {}).map(([key, field]) => {
        const value = values[key] ?? field.default;
        if (field.type === 'boolean') {
          return `<label class="check"><input type="checkbox" data-emulator-field="${escapeHtml(key)}" ${value ? 'checked' : ''}> ${escapeHtml(emulatorFieldLabel(key))}</label>`;
        }
        if (field.type === 'enum') {
          const options = (field.values || []).map(option => `<option value="${escapeHtml(option)}" ${String(option) === String(value) ? 'selected' : ''}>${escapeHtml(option)}</option>`).join('');
          return `<label class="field"><span>${escapeHtml(emulatorFieldLabel(key))}</span><select data-emulator-field="${escapeHtml(key)}">${options}</select></label>`;
        }
        return `<label class="field"><span>${escapeHtml(emulatorFieldLabel(key))}</span><input type="number" min="${field.minimum ?? 0}" max="${field.maximum ?? 999}" step="1" value="${escapeHtml(String(value))}" data-emulator-field="${escapeHtml(key)}"></label>`;
      }).join('');
      const pluginSections = (emulatorSettingsDraft.plugins || []).filter(section => section.emulator_id === entry.emulator_id);
      const pluginFields = pluginSections.map(section => {
        const properties = section.schema?.properties || {};
        const values = platform === 'global' ? (section.global || {}) : { ...(section.global || {}), ...((section.platforms || {})[platform] || {}) };
        const fields = Object.entries(properties).map(([key, field]) => {
          const value = values[key] ?? field.default ?? '';
          const label = escapeHtml(field.title || key);
          if (field.type === 'boolean') return `<label class="check"><input type="checkbox" data-plugin-emulator-field="${escapeHtml(key)}" ${value ? 'checked' : ''}> ${label}</label>`;
          if (field.type === 'enum') return `<label class="field"><span>${label}</span><select data-plugin-emulator-field="${escapeHtml(key)}">${(field.enum || []).map(option => `<option value="${escapeHtml(String(option))}" ${String(option) === String(value) ? 'selected' : ''}>${escapeHtml(String(option))}</option>`).join('')}</select></label>`;
          return `<label class="field"><span>${label}</span><input type="${field.format === 'password' ? 'password' : field.type === 'string' ? 'text' : 'number'}" value="${escapeHtml(String(value))}" data-plugin-emulator-field="${escapeHtml(key)}"></label>`;
        }).join('');
        return `<fieldset class="wide" data-plugin-emulator-section="${escapeHtml(section.plugin_id)}:${escapeHtml(section.emulator_id)}"><legend>${escapeHtml(section.plugin_name)} · ${escapeHtml(section.label)}</legend><label class="check"><input type="checkbox" data-plugin-emulator-managed ${section.managed ? 'checked' : ''}> Let this plugin manage ${escapeHtml(section.label)} settings</label><div class="form-grid">${fields || '<p class="description">No plugin settings.</p>'}</div><button type="button" class="icon-button" data-save-plugin-emulator>Save plugin settings</button></fieldset>`;
      }).join('');
      // FE-92: both boxes were rendered from the server snapshot, so the values
      // the user had just toggled were thrown away every time they changed the
      // platform. The draft carries them across renders.
      const managedDraft = emulatorSettingsDraft.managed ?? Boolean(entry.managed);
      const skipDraft = emulatorSettingsDraft.skipUpdateCheck ?? Boolean(entry.skip_update_check);
      $('emulatorSettingsBody').innerHTML = `
        <label class="check wide"><input type="checkbox" id="emulatorManaged" ${managedDraft ? 'checked' : ''}> Let OpenBox manage this emulator's launch settings</label>
        <label class="check wide"><input type="checkbox" id="emulatorSkipUpdates" ${skipDraft ? 'checked' : ''}> Skip update checks for this emulator</label>
        <label class="field wide"><span>Apply to</span><select id="emulatorSettingsPlatform"><option value="global" ${platform === 'global' ? 'selected' : ''}>Global defaults</option>${platformNames.map(name => `<option value="${escapeHtml(name)}" ${platform === name ? 'selected' : ''}>${escapeHtml(name)} override</option>`).join('')}</select></label>
        <div class="wide form-grid">${fields || '<p class="description">This emulator has no managed settings.</p>'}</div>
        ${platform !== 'global' ? `<div class="wide"><button type="button" class="icon-button" id="resetEmulatorPlatform">Reset ${escapeHtml(platform)} override</button></div>` : ''}
        ${entry.emulator_id === 'mame' ? '<p class="description wide">OpenBox installs MAME from Flathub; other builds are used when you point a profile at them.</p>' : ''}
        ${entry.version?.version ? `<p class="description wide">Detected version: ${escapeHtml(entry.version.version)}</p>` : ''}
        ${pluginFields}
      `;
      $('emulatorSettingsPlatform').onchange = event => {
        // FE-92: the checkboxes were dropped here too — the draft now keeps them.
        emulatorSettingsDraft.managed = $('emulatorManaged').checked;
        emulatorSettingsDraft.skipUpdateCheck = $('emulatorSkipUpdates').checked;
        stashEmulatorPlatform();
        emulatorSettingsDraft.platform = event.target.value;
        renderEmulatorSettings();
      };
      document.querySelectorAll('[data-save-plugin-emulator]').forEach(button => button.onclick = async () => {
        const fieldset = button.closest('[data-plugin-emulator-section]');
        const [pluginId, emulatorId] = fieldset.dataset.pluginEmulatorSection.split(':');
        const values = {};
        fieldset.querySelectorAll('[data-plugin-emulator-field]').forEach(input => {
          const key = input.dataset.pluginEmulatorField;
          if (input.type === 'checkbox') values[key] = input.checked;
          else if (input.type === 'number') values[key] = Number(input.value);
          else values[key] = input.value;
        });
        try {
          await api('/api/v2/emulators/settings', { method: 'POST', body: JSON.stringify({
            plugin_id: pluginId,
            emulator_id: emulatorId,
            platform: emulatorSettingsDraft.platform === 'global' ? '' : emulatorSettingsDraft.platform,
            values,
            managed: fieldset.querySelector('[data-plugin-emulator-managed]').checked,
          }) });
          notify(t('notify.emulators.settings_saved'));
        } catch (error) { notify(error.message); }
      });
      $('resetEmulatorPlatform')?.addEventListener('click', async event => {
        const name = emulatorSettingsDraft.platform;
        try {
          await api('/api/v2/emulators/settings', {method: 'POST', body: JSON.stringify({
            emulator_id: emulatorSettingsDraft.entry.emulator_id,
            platform: name,
            values: {},
            reset: true,
            managed: $('emulatorManaged').checked,
            skip_update_check: $('emulatorSkipUpdates').checked,
          })});
          delete emulatorSettingsDraft.platforms[name];
          if (emulatorSettingsDraft.original?.platforms) delete emulatorSettingsDraft.original.platforms[name];
          emulatorSettingsDraft.platform = 'global';
          renderEmulatorSettings();
          notify(`${name} override removed`);
        } catch (error) { notify(error.message); }
      });
    }
    async function openEmulatorSettings(appId) {
      try {
        const result = await api('/api/v2/emulators/settings');
        const entry = (result.emulators || []).find(item => item.app_id === appId);
        if (!entry) return;
        emulatorSettingsDraft = {
          entry,
          platform: 'global',
          global: { ...entry.global },
          platforms: Object.fromEntries(Object.entries(entry.platforms || {}).map(([name, values]) => [name, { ...values }])),
          plugins: result.plugins || [],
          // FE-92: the checkbox state and the server's own values travel with the
          // dialog, so a platform switch cannot revert the toggles and a save can
          // tell an edited platform from a merely visited one.
          managed: Boolean(entry.managed),
          skipUpdateCheck: Boolean(entry.skip_update_check),
          original: {
            global: { ...entry.global },
            platforms: Object.fromEntries(Object.entries(entry.platforms || {}).map(([name, values]) => [name, { ...values }])),
          },
        };
        renderEmulatorSettings();
        const dialog = $('emulatorSettingsDialog');
        const form = $('emulatorSettingsForm');
        const close = () => closeDialog(dialog);
        $('closeEmulatorSettings').onclick = close;
        $('cancelEmulatorSettings').onclick = close;
        form.onsubmit = async event => {
          event.preventDefault();
          // FE-92: the draft accumulates edits for every platform the user visits,
          // but only the visible one was posted — switching away from a platform
          // and saving silently threw those edits away.
          stashEmulatorPlatform();
          const platforms = emulatorDirtyPlatforms();
          try {
            for (const name of platforms) {
              await api('/api/v2/emulators/settings', {method:'POST', body: JSON.stringify({
                emulator_id: emulatorSettingsDraft.entry.emulator_id,
                platform: name === 'global' ? '' : name,
                values: name === 'global' ? emulatorSettingsDraft.global : emulatorSettingsDraft.platforms[name],
                reset: name !== 'global' && !Object.keys(emulatorSettingsDraft.platforms[name] || {}).length,
                managed: $('emulatorManaged').checked,
                skip_update_check: $('emulatorSkipUpdates').checked,
              })});
            }
            const platform = emulatorSettingsDraft.platform;
            notify(platform === 'global' ? 'Emulator defaults saved' : `${platform} overrides saved`);
            close();
          } catch (error) { notify(error.message); }
        };
        openDialog(dialog);
      } catch (error) { notify(error.message); }
    }
    function renderEmulators(emulators) {
      initDefs();
      // Automatic installation is a Flatpak channel; gate it on the platform
      // capability contract (ADR 0086), not on an OS name.
      const flatpak = nativeCaps.features?.flatpak === true;
      $('emulatorCatalog').innerHTML = `<div class="extras"><button type="button" class="primary" id="installAllEmulators"${flatpak ? '' : ' hidden'}>Install all available emulators</button><button type="button" class="icon-button" id="updateAllEmulators">Update installed emulators</button></div>` + emulators.map(emulator => {
        const state = emulator.job.state || (emulator.installed ? 'installed' : 'available');
        const active = FACADE_ACTIVE.has(state);
        const label = active ? 'Installing...' : emulator.installed ? 'Add profiles' : state === 'error' ? 'Retry' : 'Install';
        const openButton = emulator.installed ? `<button type="button" class="icon-button" data-open-emulator="${escapeHtml(emulator.app_id)}">Open</button>` : '';
        const settingsButton = emulator.installed && EMULATOR_SETTINGS_IDS[emulator.app_id] ? `<button type="button" class="icon-button" data-emulator-settings="${escapeHtml(emulator.app_id)}">Settings</button>` : '';
        const updateButton = emulator.installed && emulator.mode === 'flatpak' ? `<button type="button" class="icon-button" data-update-emulator="${escapeHtml(emulator.app_id)}">Update</button>` : '';
        const installButton = `<button type="button" class="icon-button" ${active || (!emulator.installed && !emulator.can_install) ? 'disabled' : ''}${!flatpak && !emulator.installed ? ' hidden' : ''} data-emulator="${escapeHtml(emulator.app_id)}" data-installed="${emulator.installed}">${label}</button>`;
        return `<div class="emulator-item" title="${escapeHtml(emulator.job.error || '')}"><div><strong>${escapeHtml(emulator.name)}</strong><small>${escapeHtml(emulator.platforms.join(' · '))} · ${escapeHtml(state)}${emulator.version ? ` · v${escapeHtml(emulator.version)}` : ''}${emulator.update_available ? ` · update ${escapeHtml(emulator.latest_version || 'available')}` : ''}${emulator.skip_update_check ? ' · update checks off' : ''}</small></div><div class="emulator-actions">${openButton}${settingsButton}${updateButton}${installButton}</div></div>`;
      }).join('');
      $('installAllEmulators').onclick = async () => {
        try {
          await api('/api/emulators/install-all',{method:'POST',body:'{}'});
          notify(t('notify.settings.installing_all'));
          watchInstallAll();
        } catch(error) { notify(error.message); }
      };
      $('updateAllEmulators').onclick = async () => {
        try {
          await api('/api/emulators/update-all',{method:'POST',body:'{}'});
          notify(t('notify.settings.updating_installed'));
          watchInstallAll('update_all');
        } catch(error) { notify(error.message); }
      };
      document.querySelectorAll('[data-update-emulator]').forEach(button => button.onclick = async () => {
        try { await api('/api/emulators/update',{method:'POST',body:JSON.stringify({app_id:button.dataset.updateEmulator})}); notify(t('notify.settings.updating_emulator')); watchEmulator(button.dataset.updateEmulator); } catch(error) { notify(error.message); }
      });
      document.querySelectorAll('[data-open-emulator]').forEach(button => button.onclick = async () => {
        try { await api('/api/emulators/open',{method:'POST',body:JSON.stringify({app_id:button.dataset.openEmulator})}); notify(t('notify.settings.emulator_launched')); } catch(error) { notify(error.message); }
      });
      document.querySelectorAll('[data-emulator-settings]').forEach(button => button.onclick = () => openEmulatorSettings(button.dataset.emulatorSettings));
      document.querySelectorAll('[data-emulator]').forEach(button => button.onclick = async () => {
        const emulator = emulators.find(item => item.app_id === button.dataset.emulator);
        if (emulator.installed) {
          const current = new Set($('profilesText').value.split('\n').map(line => line.split('=',1)[0].trim()));
          const lines = Object.entries(emulator.profiles).filter(([platform]) => !current.has(platform)).map(([platform,command]) => `${platform} = ${command}`);
          $('profilesText').value = [$('profilesText').value,...lines].filter(Boolean).join('\n');
          notify(lines.length ? 'Profiles added. Save to apply them.' : 'Those profiles are already configured');
          return;
        }
        try {
          await api('/api/emulators/install',{method:'POST',body:JSON.stringify({app_id:emulator.app_id})});
          notify(t('notify.settings.installing_emulator', {name: emulator.name}));
          watchEmulator(emulator.app_id);
        } catch(error) { notify(error.message); }
      });
    }
    async function watchEmulator(appId) {
      try {
        const result = await api('/api/emulators');
        renderEmulators(result.emulators);
        const emulator = result.emulators.find(item => item.app_id === appId);
        if (FACADE_ACTIVE.has(emulator?.job.state)) return setTimeout(() => watchEmulator(appId), 1500);
        if (emulator?.job.state === 'done') {
          const profiles = await api('/api/profiles');
          $('profilesText').value = Object.entries(profiles.profiles).sort().map(([platform,command]) => `${platform} = ${command}`).join('\n');
          notify(`${emulator.name} installed and configured`);
        } else if (emulator?.job.state === 'error') notify(emulator.job.error);
      } catch(error) { notify(error.message); }
    }
    async function watchInstallAll(key = 'install_all') {
      try {
        const result = await api('/api/emulators');
        renderEmulators(result.emulators);
        const snap = result[key];
        if (FACADE_ACTIVE.has(snap?.state)) return setTimeout(() => watchInstallAll(key), 2000);
        if (snap?.state === 'done') {
          const profiles = await api('/api/profiles');
          $('profilesText').value = Object.entries(profiles.profiles).sort().map(([platform,command]) => `${platform} = ${command}`).join('\n');
          const count = (key === 'update_all' ? snap.updated?.length : snap.installed?.length) || 0;
          notify(t('notify.settings.emulators_installed', {count}));
        } else if (snap?.state === 'error') notify(snap.error || (key === 'update_all' ? 'Update all failed' : 'Install all failed'));
      } catch(error) { notify(error.message); }
    }
    let perfDraft = {};
    // Per-platform answers are cached: the sidebar calls this on every platform click, and the selection
    // only changes through the themes dialog (which asks for a fresh read).
    const themeCache = new Map();
    async function loadTheme(fresh = false) {
      const platform = AppState.platform === 'all' ? '' : AppState.platform;
      if (fresh) themeCache.clear();
      let result = themeCache.get(platform);
      if (!result) {
        result = await api(`/api/themes?platform=${encodeURIComponent(platform)}`);
        themeCache.set(platform, result);
      }
      AppState.appSettings.theme = result.selected || '';
      const link = $('themeStylesheet');
      const href = result.selected ? apiPath(`/api/theme.css?name=${encodeURIComponent(result.selected)}&token=${encodeURIComponent(token)}`) : '';
      // FE-131: the Default theme is "no stylesheet", and `link.href = ''` is not
      // the same thing -- an empty href resolves to the document URL, so choosing
      // Default fetched `/`, parsed the HTML as CSS, and left `.theme-switching`
      // on for its full 1.5 s backstop waiting for a `load` that never came.
      const currentHref = link.getAttribute('href') || '';
      if (currentHref !== href) {
        const root = document.documentElement;
        // Cross-fade a live theme switch (not the first paint); reduced motion zeroes the token so it is skipped.
        if (currentHref && motionMs('--dur-base') > 1) {
          root.classList.add('theme-switching');
          // Two exits: the stylesheet's own `load` event, and a bounded backstop
          // in case it never fires (a cached or errored response). The backstop
          // is derived from the same token as the animation it guards, so it
          // cannot outlive a theme that is cut short by reduced motion. It used
          // to be a hardcoded 1500, which is exactly what the duration-token
          // rule bans -- it survived only because the old gate was an `or`.
          const wait = motionMs('--dur-base') + 50;
          const done = () => setTimeout(() => root.classList.remove('theme-switching'), wait);
          if (href) {
            link.addEventListener('load', done, { once: true });
            setTimeout(() => root.classList.remove('theme-switching'), wait + 1500);
          } else {
            done();
          }
        }
        if (href) link.href = href;
        else link.removeAttribute('href');
        window.dispatchEvent(new CustomEvent('openbox:theme-changed', { detail: { theme: result.selected || '' } }));
      }
      if (!platform) { try { localStorage.setItem('openbox.theme', result.selected || ''); } catch {} }
      return result;
    }
    const THEME_SWATCH_KEYS = ['bg','surface-card','brand','text','muted'];
    function themeSwatch(css, key) {
      const match = css.match(new RegExp(`--${key}\\s*:\\s*(#[0-9a-fA-F]{3,8})`));
      return match ? match[1] : '';
    }
    async function loadThemePalettes(names) {
      const palettes = {};
      await Promise.all(['', ...names].map(async name => {
        const url = name ? apiPath(`/api/theme.css?name=${encodeURIComponent(name)}&token=${encodeURIComponent(token)}`) : '/static/app.css';
        try {
          const response = await fetch(url);
          const css = response.ok ? await response.text() : '';
          palettes[name] = THEME_SWATCH_KEYS.map(key => themeSwatch(css, key));
        } catch { palettes[name] = []; }
      }));
      return palettes;
    }
    function renderThemeGallery(result, palettes) {
      const gallery = $('themeGallery');
      if (!gallery) return;
      const names = ['', ...result.themes];
      gallery.innerHTML = names.map((name, index) => `<button type="button" class="theme-card${name === result.selected ? ' selected' : ''}" data-theme-index="${index}" aria-pressed="${name === result.selected}"><span class="theme-swatches" aria-hidden="true"></span><span class="theme-name">${escapeHtml(name || t('themes.default_theme'))}</span><span class="theme-current">${name === result.selected ? escapeHtml(t('themes.current')) : ''}</span></button>`).join('');
      gallery.querySelectorAll('.theme-card').forEach(button => {
        const palette = palettes[names[Number(button.dataset.themeIndex)]] || [];
        const swatches = button.querySelector('.theme-swatches');
        THEME_SWATCH_KEYS.forEach((key, index) => {
          const swatch = document.createElement('span');
          swatch.className = 'theme-swatch';
          swatch.dataset.key = key;
          if (/^#[0-9a-fA-F]{3,8}$/.test(palette[index] || '')) swatch.style.setProperty('--swatch', palette[index]);
          swatches.appendChild(swatch);
        });
        button.onclick = () => {
          $('themeSelect').value = names[Number(button.dataset.themeIndex)];
          gallery.querySelectorAll('.theme-card').forEach(item => {
            item.classList.toggle('selected', item === button);
            item.setAttribute('aria-pressed', String(item === button));
          });
        };
      });
    }
    async function openThemes() {
      try {
        const result = await loadTheme(true);
        const platforms = [...new Set(AppState.games.map(game => game.platform).filter(Boolean))].sort();
        $('themeScope').innerHTML = '<option value="">All platforms</option>' + platforms.map(name => `<option>${escapeHtml(name)}</option>`).join('');
        $('themeScope').value = AppState.platform === 'all' ? '' : AppState.platform;
        $('themeSelect').innerHTML = `<option value="">${escapeHtml(t('themes.default_theme'))}</option>` + result.themes.map(name => `<option>${escapeHtml(name)}</option>`).join('');
        $('themeSelect').value = result.selected;
        const palettes = await loadThemePalettes(result.themes);
        renderThemeGallery(result, palettes);
        $('themeGallery').hidden = Boolean($('themeScope').value);
        $('themeScope').onchange = async () => {
          const scoped = await api(`/api/themes?platform=${encodeURIComponent($('themeScope').value)}`);
          $('themeSelect').value = scoped.selected;
          $('themeGallery').hidden = Boolean($('themeScope').value);
        };
        if (!$('themesDialog').open) $('themesDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    async function openAchievements() {
      try {
        const result = await api('/api/ra/settings');
        $('raUsername').value = result.username || '';
        $('raApiKey').value = '';
        $('raApiKey').required = !result.configured;
        $('raProfile').textContent = result.configured ? `${result.username} · ${result.points} points${result.motto ? ` · ${result.motto}` : ''}` : 'Get your web API key from your RetroAchievements settings.';
        $('achievementsDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    async function openPlugins() {
      try {
        const result = await api('/api/plugins');
        renderInstalledPlugins(result);
        wirePluginTabs();
        if (!$('pluginsDialog').open) $('pluginsDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    // Plugins 2.0 (F1a/F1b/F1c/F1f): trust prompts, permission prompts,
    // per-plugin settings forms, and the catalog browser tab.
    function renderInstalledPlugins(result) {
      // The trust prompt is the sandbox-unavailable signal: /api/plugins
      // reports sandbox status per host, no separate platform flag needed.
      const sandboxUnavailable = result.sandbox === 'unavailable';
      $('pluginList').hidden = false;
      $('pluginBrowse').hidden = true;
      $('pluginList').innerHTML = result.plugins.length ? result.plugins.map(plugin => {
        const trustUi = plugin.valid && sandboxUnavailable
          ? (plugin.trusted
            ? `<span class="badge">${escapeHtml(t('plugins.trust_trusted'))}</span> <button type="button" class="icon-button" data-revoke-trust="${escapeHtml(plugin.id)}">${escapeHtml(t('plugins.trust_revoke'))}</button>`
            : `${plugin.retrust ? `<small>${escapeHtml(t('plugins.trust_retrust'))}</small> ` : ''}<button type="button" class="icon-button" data-trust-plugin="${escapeHtml(plugin.id)}" data-trust-name="${escapeHtml(plugin.name)}" data-trust-version="${escapeHtml(plugin.version)}" data-trust-checksum="${escapeHtml(plugin.checksum || '')}">${escapeHtml(t('plugins.trust_run'))}</button>`)
          : '';
        const settingsUi = plugin.valid && plugin.settings && Object.keys(plugin.settings.properties || {}).length
          ? ` <button type="button" class="icon-button" data-plugin-settings="${escapeHtml(plugin.id)}">${escapeHtml(t('plugins.settings_title'))}</button>`
          : '';
        const permUi = plugin.valid && (plugin.permissions || []).length
          ? `<small> · ${escapeHtml((plugin.permissions || []).join(', '))}</small>`
          : '';
        const capabilities = plugin.capabilities && typeof plugin.capabilities === 'object'
          ? Object.entries(plugin.capabilities).flatMap(([kind, capability]) => {
            if (Array.isArray(capability)) return capability.map(item => `${kind}: ${item.label || item.emulator_id || ''}`);
            return [capability && typeof capability === 'object' ? `${kind}: ${capability.name || capability.id || ''}` : kind];
          }).filter(Boolean)
          : [];
        const capabilityUi = capabilities.length ? `<small> · ${escapeHtml(capabilities.join(' · '))}</small>` : '';
        const metaUi = plugin.description ? `<small>${escapeHtml(plugin.description)}</small>` : '';
        const authorUi = plugin.author ? `<small> · ${escapeHtml(plugin.author)}</small>` : '';
        const homepageUi = plugin.homepage ? ` <a href="${escapeHtml(plugin.homepage)}" target="_blank" rel="noopener noreferrer">Homepage</a>` : '';
        return `<div class="emulator-item"><div><strong>${escapeHtml(plugin.name)} · ${escapeHtml(plugin.version)}</strong><small>${escapeHtml(plugin.id)} · ${escapeHtml((plugin.hooks || []).join(', ') || 'no hooks')}${authorUi}${homepageUi}</small>${metaUi}${capabilityUi}${permUi}</div><span>${trustUi}${settingsUi}</span><button type="button" class="icon-button" data-toggle-plugin="${escapeHtml(plugin.id)}" data-enabled="${plugin.enabled}">${plugin.enabled ? 'Disable' : 'Enable'}</button><button type="button" class="playlist-delete" data-remove-plugin="${escapeHtml(plugin.id)}" aria-label="Remove ${escapeHtml(plugin.name)}">×</button></div>`;
      }).join('') : '<p class="description">No plugins installed.</p>';
      document.querySelectorAll('[data-toggle-plugin]').forEach(button => button.onclick = async () => {
        try {
          const enable = button.dataset.enabled !== 'true';
          await api('/api/plugins/toggle',{method:'POST',body:JSON.stringify({id:button.dataset.togglePlugin,enabled:enable})});
          await openPlugins();
          if (enable) await maybePromptPluginPermissions(button.dataset.togglePlugin);
        } catch(error) { notify(error.message); }
      });
      document.querySelectorAll('[data-remove-plugin]').forEach(button => button.onclick = async () => {
        const ok = await confirmAction({
          title: 'Remove plugin',
          message: `Remove ${button.dataset.removePlugin}?`,
          consequence: 'A recoverable copy will be retained.',
        });
        if (!ok) return;
        try { await api('/api/plugins/remove',{method:'POST',body:JSON.stringify({id:button.dataset.removePlugin})}); await openPlugins(); notify(t('notify.settings.plugin_removed')); } catch(error) { notify(error.message); }
      });
      document.querySelectorAll('[data-trust-plugin]').forEach(button => button.onclick = () => promptPluginTrust(button));
      document.querySelectorAll('[data-revoke-trust]').forEach(button => button.onclick = async () => {
        try {
          await api('/api/v2/plugins/trust',{method:'POST',body:JSON.stringify({id:button.dataset.revokeTrust,trusted:false})});
          await openPlugins();
        } catch(error) { notify(error.message); }
      });
      document.querySelectorAll('[data-plugin-settings]').forEach(button => button.onclick = () => openPluginSettings(button.dataset.pluginSettings));
    }
    function permissionLabel(permission) {
      const key = `plugins.perm_${permission}`;
      const label = t(key);
      return label === key ? permission : label;
    }
    async function maybePromptPluginPermissions(pluginId) {
      // Android-style grant prompt at install/enable time (F1b).
      try {
        const result = await api('/api/plugins');
        const plugin = (result.plugins || []).find(item => item.id === pluginId);
        const wanted = ((plugin && plugin.permissions) || []).filter(permission => !((plugin && plugin.granted_permissions) || []).includes(permission));
        if (!plugin || !plugin.valid || !wanted.length) return;
        const ok = await confirmAction({
          title: t('plugins.perm_title'),
          message: `${plugin.name}: ${t('plugins.perm_intro')}`,
          consequence: wanted.map(permissionLabel).join('\n'),
          confirmLabel: t('plugins.perm_grant'),
        });
        if (!ok) return;
        await api('/api/v2/plugins/permissions',{method:'POST',body:JSON.stringify({id:pluginId,permissions:wanted})});
        await openPlugins();
      } catch(error) { notify(error.message); }
    }
    async function promptPluginTrust(button) {
      // Per-plugin trust prompt for sandbox-unavailable hosts (F1a). The
      // grant is bound to the package checksum; updates re-prompt.
      const ok = await confirmAction({
        title: t('plugins.trust_title'),
        message: `${button.dataset.trustName} ${button.dataset.trustVersion}: ${t('plugins.trust_intro')}`,
        consequence: `${t('plugins.trust_checksum')}: ${button.dataset.trustChecksum}`,
        confirmLabel: t('plugins.trust_run'),
      });
      if (!ok) return;
      try {
        await api('/api/v2/plugins/trust',{method:'POST',body:JSON.stringify({id:button.dataset.trustPlugin,trusted:true})});
        await openPlugins();
        notify(t('plugins.trust_trusted'));
      } catch(error) { notify(error.message); }
    }
    async function openPluginSettings(pluginId) {
      // Settings form renderer from the manifest JSON Schema (F1c):
      // text / number / boolean / enum / password fields.
      try {
        const result = await api(`/api/v2/plugins/settings?id=${encodeURIComponent(pluginId)}`);
        const values = result.values || {};
        // FE-96: `#pluginsDialog` is its own surface — its fields must not carry
        // the Settings search markers.
        const fields = pluginSettingsFields(result.schema, values, { pluginName: pluginId, idPrefix: pluginId, settingsField: false });
        const credentialKeys = (result.credentials && result.credentials.keys) || [];
        const credentialClear = new Set();
        const credentialRows = credentialKeys.map(key => `
          <div class="emulator-item" data-credential-row data-credential-key="${escapeHtml(key)}">
            <div><strong>${escapeHtml(key)}</strong><small>Stored credential · leave blank to keep</small></div>
            <input type="password" data-credential-value autocomplete="new-password" aria-label="New value for ${escapeHtml(key)}">
            <button type="button" class="icon-button" data-clear-credential>Remove</button>
          </div>`).join('');
        const credentialsUi = `<div class="wide"><div class="section-title">Capability credentials</div><p class="description">Values are injected only into capability hooks and are never returned to this page.</p>${credentialRows || '<p class="description">No credentials stored.</p>'}<div class="emulator-item" data-credential-new><div><strong>Add credential</strong><small>Name and secret value</small></div><input type="text" data-credential-key placeholder="name" aria-label="Credential name"><input type="password" data-credential-value placeholder="value" autocomplete="new-password" aria-label="Credential value"></div></div>`;
        // FE-96: every query below used to run on `document`, so a second plugin
        // form elsewhere in the DOM (the storefront's, or the plugins dialog) could
        // contribute its `Clear stored` ticks — clearing the wrong plugin's secret.
        const form = $('pluginList');
        form.innerHTML = `<h3>${escapeHtml(t('plugins.settings_title'))}</h3><div class="form-grid">${fields || `<p class="description">${escapeHtml(t('plugins.browse_empty'))}</p>`}${credentialsUi}</div><div class="extras"><button type="button" class="primary" id="savePluginSettings">${escapeHtml(t('plugins.settings_save'))}</button><button type="button" class="icon-button" id="backPluginSettings">${escapeHtml(t('plugins.browse_back'))}</button></div>`;
        form.querySelectorAll('[data-clear-credential]').forEach(button => button.onclick = () => {
          const row = button.closest('[data-credential-row]');
          if (!row) return;
          credentialClear.add(row.dataset.credentialKey);
          row.remove();
        });
        $('backPluginSettings').onclick = () => openPlugins();
        $('savePluginSettings').onclick = async () => {
          const body = collectPluginSettings(form);
          const credentialValues = {};
          form.querySelectorAll('[data-credential-row], [data-credential-new]').forEach(row => {
            const key = row.dataset.credentialKey || row.querySelector('[data-credential-key]')?.value.trim();
            const value = row.querySelector('[data-credential-value]')?.value || '';
            if (key && value) credentialValues[key] = value;
          });
          try {
            await api('/api/v2/plugins/settings',{method:'POST',body:JSON.stringify({id:pluginId,values:body,clear_secrets:[...form.querySelectorAll('[data-plugin-clear-secret]:checked')].map(input => input.dataset.pluginClearSecret)})});
            if (Object.keys(credentialValues).length || credentialClear.size) {
              await api('/api/v2/plugins/credentials',{method:'POST',body:JSON.stringify({id:pluginId,values:credentialValues,clear:[...credentialClear]})});
            }
            notify(t('plugins.settings_saved'));
            await openPlugins();
          } catch(error) { notify(error.message); }
        };
      } catch(error) { notify(error.message); }
    }
    function wirePluginTabs() {
      const showInstalled = () => { $('pluginList').hidden = false; $('pluginBrowse').hidden = true; };
      const showBrowse = () => { $('pluginList').hidden = true; $('pluginBrowse').hidden = false; renderPluginBrowse(); };
      $('pluginTabInstalled').onclick = showInstalled;
      $('pluginTabBrowse').onclick = showBrowse;
    }
    async function renderPluginBrowse() {
      // Catalog browser tab (F1f): enriched entries with install/update state.
      try {
        const result = await api('/api/v2/plugins/catalog');
        const entries = result.catalog || [];
        $('pluginBrowse').innerHTML = entries.length ? entries.map(entry => {
          const stateBadge = entry.installed
            ? `<span class="badge">${escapeHtml(t(entry.update_available ? 'plugins.browse_update' : 'plugins.browse_installed'))}</span>`
            : '';
          const action = entry.local_only || (entry.installed && !entry.update_available) ? '' :
            `<button type="button" class="icon-button" data-install-catalog="${escapeHtml(entry.id)}" data-install-name="${escapeHtml(entry.name)}">${escapeHtml(t(entry.update_available ? 'plugins.browse_update' : 'plugins.browse_install'))}</button>`;
          const repair = entry.installed && !entry.local_only
            ? `<button type="button" class="icon-button" data-repair-plugin="${escapeHtml(entry.id)}" data-repair-name="${escapeHtml(entry.name)}">${escapeHtml(t('plugins.repair'))}</button>`
            : '';
          const byline = [escapeHtml(entry.author || ''), entry.homepage
            ? `<a href="${escapeHtml(entry.homepage)}" target="_blank" rel="noopener noreferrer">Homepage</a>`
            : ''].filter(Boolean).join(' · ');
          return `<div class="emulator-item"><div><strong>${escapeHtml(entry.name)} · ${escapeHtml(entry.version)}</strong><small>${escapeHtml(entry.description || '')}${byline ? ` · ${byline}` : ''}</small></div><span>${stateBadge}</span>${action}${repair}</div>`;
        }).join('') : `<p class="description">${escapeHtml(t('plugins.browse_empty'))}</p>`;
        document.querySelectorAll('[data-repair-plugin]').forEach(button => button.onclick = async () => {
          try {
            await api('/api/v2/plugins/repair',{method:'POST',body:JSON.stringify({id:button.dataset.repairPlugin})});
            await openPlugins();
            notify(t('plugins.repair_done', {name: button.dataset.repairName}));
          } catch(error) { notify(error.message); }
        });
        document.querySelectorAll('[data-install-catalog]').forEach(button => button.onclick = async () => {
          try {
            await api('/api/plugins/catalog/install',{method:'POST',body:JSON.stringify({id:button.dataset.installCatalog})});
            await openPlugins();
            await maybePromptPluginPermissions(button.dataset.installCatalog);
            notify(`${button.dataset.installName} installed from catalog`);
          } catch(error) { notify(error.message); }
        });
      } catch(error) { notify(error.message); }
    }
    async function renderJobsPanel() {
      try {
        const result = await api('/api/v2/jobs?limit=50');
        const jobs = Array.isArray(result.jobs) ? result.jobs : [];
        const active = jobs.filter(job => ['running', 'queued', 'cancelling'].includes(job.state));
        const finished = jobs.filter(job => ['done', 'partial', 'error', 'cancelled', 'interrupted'].includes(job.state)).slice(0, 5);
        if (!active.length && !finished.length) { $('jobsPanel').hidden = true; return; }
        const stateClass = state => state === 'error' ? 'danger' : (state === 'running' || state === 'queued' || state === 'cancelling') ? 'active' : '';
        const label = job => job.title || job.type || job.job_id;
        const rows = [
          ...active.map(job => `<div class="job-row"><strong>${escapeHtml(label(job))}</strong><span class="badge ${stateClass(job.state)}">${escapeHtml(job.state)}</span>${job.message ? `<small>${escapeHtml(job.message)}</small>` : ''}${job.error ? `<small>${escapeHtml(job.error)}</small>` : ''}</div>`),
          ...finished.map(job => `<div class="job-row"><strong>${escapeHtml(label(job))}</strong><span class="badge ${stateClass(job.state)}">${escapeHtml(job.state)}</span>${job.error ? `<small>${escapeHtml(job.error)}</small>` : ''}</div>`),
        ];
        $('jobsPanel').innerHTML = `<h3>Background jobs</h3><div class="facts">${rows.join('')}</div>`;
        $('jobsPanel').hidden = false;
      } catch (error) { /* jobs view is best-effort; never block the audit */ }
    }
    function ensureHealthTools() {
      const dialog = $('healthDialog');
      const actions = dialog?.querySelector('.dialog-actions');
      if (!actions || actions.querySelector('#repairButton')) return;
      const score = document.createElement('button');
      score.type = 'button';
      score.id = 'healthScoreButton';
      score.className = 'icon-button';
      score.textContent = t('health.open');
      score.onclick = () => { dialog.close(); openHealthScore(); };
      const repair = document.createElement('button');
      repair.type = 'button';
      repair.id = 'repairButton';
      repair.className = 'icon-button';
      repair.textContent = t('repair.open');
      repair.onclick = () => { dialog.close(); openRepairWizard(); };
      const scanSaves = $('scanAllSaves');
      if (scanSaves) scanSaves.hidden = AppState.appSettings.save_management_enabled === false;
      const duplicates = document.createElement('button');
      duplicates.type = 'button';
      duplicates.id = 'duplicatesButton';
      duplicates.className = 'icon-button';
      duplicates.textContent = t('duplicates.open');
      duplicates.onclick = () => { dialog.close(); openDuplicatesDialog(); };
      actions.insertBefore(duplicates, actions.firstChild);
      actions.insertBefore(repair, duplicates);
      actions.insertBefore(score, repair);
      initHealthSse();
    }
    function auditSourceLabel(issue) {
      const source = String(issue.source || 'Local');
      return issue.source_label || AppState.sourceLabels?.[source] || source;
    }
    function renderAuditIssues() {
      const all = Array.isArray(AppState.auditIssues) ? AppState.auditIssues : [];
      const select = $('auditSourceFilter');
      const tools = $('auditSourceTools');
      if (!select || !tools) return;
      const sources = [...new Set(all.map(issue => String(issue.source || 'Local')))].sort();
      const selected = sources.includes(select.value) ? select.value : '';
      select.innerHTML = '<option value="">All sources</option>' + sources.map(source => {
        const label = all.find(issue => String(issue.source || 'Local') === source);
        return `<option value="${escapeHtml(source)}">${escapeHtml(auditSourceLabel(label || {source}))}</option>`;
      }).join('');
      select.value = selected;
      tools.hidden = !all.length;
      const counts = new Map();
      all.forEach(issue => {
        const source = String(issue.source || 'Local');
        const entry = counts.get(source) || {label: auditSourceLabel(issue), count: 0};
        entry.count += 1;
        counts.set(source, entry);
      });
      $('auditSourceChips').innerHTML = [...counts].map(([source, entry]) => `<button type="button" class="icon-button" data-audit-source="${escapeHtml(source)}">${escapeHtml(entry.label)} · ${entry.count}</button>`).join('');
      const visible = selected ? all.filter(issue => String(issue.source || 'Local') === selected) : all;
      $('healthIssues').innerHTML = visible.length
        ? `<table><thead><tr><th>Game</th><th>Issue</th><th>Detail</th><th>Source</th></tr></thead><tbody>${visible.map(issue => `<tr><td><button type="button" class="icon-button" data-audit-game="${issue.id}">${escapeHtml(issue.game)}</button></td><td>${escapeHtml(issue.type || '')}</td><td>${escapeHtml(issue.detail || '')}</td><td>${escapeHtml(auditSourceLabel(issue))}</td></tr>`).join('')}</tbody></table>`
        : `<p class="description">${all.length ? 'No issues from this source.' : 'No library issues found.'}</p>`;
      document.querySelectorAll('[data-audit-game]').forEach(button => button.onclick = () => { AppState.selectedId = Number(button.dataset.auditGame); $('healthDialog').close(); render(); });
      document.querySelectorAll('[data-audit-source]').forEach(button => button.onclick = () => { select.value = button.dataset.auditSource; renderAuditIssues(); });
    }
    async function health() {
      try {
        const result = await api('/api/health',{method:'POST',body:'{}'});
        const cloudLine = AppState.appSettings.last_cloud_sync
          ? `Last statistics sync: ${AppState.appSettings.last_cloud_sync.replace('T', ' ')}`
          : (AppState.appSettings.last_cloud_sync_error ? `Last statistics sync failed: ${AppState.appSettings.last_cloud_sync_error}` : 'Statistics sync: not synced yet');
        $('healthSummary').innerHTML = `<h3>Audit summary</h3><div class="facts">${fact('Games',result.games)}${fact('Missing games',result.missing)}${fact('Duplicates',result.duplicates)}${fact('Missing box fronts',result.missing_media)}${fact('Statistics sync',cloudLine)}</div>`;
        AppState.auditIssues = Array.isArray(result.issues) ? result.issues : [];
        renderAuditIssues();
        $('dedupeButton').disabled = !result.duplicates;
        ensureHealthTools();
        $('auditSourceFilter').onchange = renderAuditIssues;
        renderHealthScoreCard();
        renderJobsPanel();
        if (!$('healthDialog').open) $('healthDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    function currentFilterRules() {
      const rules = {
        platform: AppState.platform,
        platform_category: AppState.platformCategory,
        view: $('view').value,
        query: $('sidebarSearch').value.trim(),
        esrb: $('esrbFilter')?.value || '',
        progress: AppState.explorerRules.progress || ($('view').value === 'playing' ? 'Playing' : ''),
        ...AppState.smartFilterRules,
      };
      const source = $('sourceFilter')?.value || '';
      const excludedSources = new Set((AppState.filterExclusions?.source || []).map(value => String(value).toLowerCase()));
      if (source && !excludedSources.has(source.toLowerCase())) rules.source = source;
      if (Object.keys(AppState.filterExclusions || {}).length) rules.exclude = {...AppState.filterExclusions};
      return rules;
    }
    async function savePreset() {
      const name = await promptInput({ title: 'Save filter preset', label: 'Filter preset name', defaultValue: AppState.activeFilterPreset || AppState.activePlaylist });
      if (!name?.trim()) return;
      const bigbox_quick = await confirmAction({
        title: 'Pin to Big Box',
        message: 'Pin this preset to Big Box quick-switch?',
      });
      const rules = currentFilterRules();
      try {
        await api('/api/filter-presets',{method:'POST',body:JSON.stringify({name:name.trim(),rules,bigbox_quick})});
        AppState.activeFilterPreset = name.trim();
        AppState.activePlaylist = '';
        await refresh();
        notify(t('notify.settings.filter_preset_saved'));
      } catch(error) { notify(error.message); }
    }
    async function saveFilter() {
      const name = await promptInput({ title: 'Save playlist', label: 'Playlist name', defaultValue: AppState.activePlaylist });
      if (!name?.trim()) return;
      const rules = currentFilterRules();
      try {
        await api('/api/playlists',{method:'POST',body:JSON.stringify({name:name.trim(),type:'filter',rules})});
        AppState.activePlaylist = name.trim();
        await refresh();
        notify(t('notify.settings.playlist_saved'));
      } catch(error) { notify(error.message); }
    }
    async function saveManualPlaylist(name, members, parent = '', notes = '') {
      const cleanName = String(name || '').trim();
      if (!cleanName) return false;
      try {
        await api('/api/playlists',{method:'POST',body:JSON.stringify({name:cleanName,type:'manual',rules:{},members,parent,notes})});
        await refresh();
        notify(t('notify.settings.manual_playlist_saved'));
        return true;
      } catch(error) { notify(error.message); return false; }
    }
    async function createManualPlaylist(seedId = null) {
      const name = await promptInput({ title: 'New manual playlist', label: 'Manual playlist name' });
      if (!name?.trim()) return;
      const parent = await promptInput({ title: 'Parent playlist', label: 'Parent playlist (optional)', defaultValue: '' }) || '';
      await saveManualPlaylist(name, seedId === null ? [] : [seedId], parent);
    }
    async function addGamesToPlaylist(name, ids) {
      const playlist = playlistFor(name);
      if (!playlist) return;
      if (playlist.type !== 'manual') return notify(t('notify.settings.filter_playlist_rules'));
      const members = [...new Set([...(playlist.members || []), ...ids.map(id => AppState.games.find(game => game.id === id)?.game_id || id)])];
      await saveManualPlaylist(name, members, playlist.parent, playlist.notes);
    }
    async function updateManualPlaylist(playlist, members) {
      await saveManualPlaylist(playlist.name, members, playlist.parent, playlist.notes);
      openPlaylists();
    }
    async function openPlaylists() {
      $('playlistManagerList').innerHTML = AppState.playlists.length ? AppState.playlists.map(item => {
        const members = (item.members || []).map(value => AppState.games.find(game => String(game.game_id) === String(value))).filter(Boolean);
        const memberRows = item.type === 'manual' ? `<div class="member-list">${members.map((game,index) => `<div class="member-row"><span>${escapeHtml(game.name)}</span><button type="button" class="icon-button" data-playlist-name="${escapeHtml(item.name)}" data-playlist-index="${index}" data-playlist-direction="up">↑</button><button type="button" class="icon-button" data-playlist-name="${escapeHtml(item.name)}" data-playlist-index="${index}" data-playlist-direction="down">↓</button></div>`).join('') || '<span class="description">No games yet.</span>'}</div>` : '';
        return `<div class="playlist-manager-item"><div><strong>${escapeHtml(item.name)}</strong><small>${item.type === 'manual' ? `${members.length} ordered games` : 'Filter playlist'}${item.parent ? ` · under ${escapeHtml(item.parent)}` : ''}</small>${memberRows}</div><div class="playlist-manager-actions"><button type="button" class="icon-button" data-edit-playlist="${escapeHtml(item.name)}">Edit</button><button type="button" class="playlist-delete" data-manager-delete-playlist="${escapeHtml(item.name)}" aria-label="Delete ${escapeHtml(item.name)}">×</button></div></div>`;
      }).join('') : '<p class="description">No playlists yet.</p>';
      document.querySelectorAll('[data-manager-delete-playlist]').forEach(button => button.onclick = () => deletePlaylist(button.dataset.managerDeletePlaylist).then(openPlaylists));
      document.querySelectorAll('[data-edit-playlist]').forEach(button => button.onclick = async () => {
        const item = playlistFor(button.dataset.editPlaylist);
        if (!item) return;
        const notes = await promptInput({ title: 'Edit playlist notes', label: 'Playlist notes', defaultValue: item.notes || '' });
        if (notes === null) return;
        if (item.type === 'manual') updateManualPlaylist({ ...item, notes }, item.members || []);
        else api('/api/playlists',{method:'POST',body:JSON.stringify({...item,notes})}).then(refresh).then(openPlaylists).catch(error => notify(error.message));
      });
      document.querySelectorAll('[data-playlist-index]').forEach(button => button.onclick = () => {
        const item = playlistFor(button.dataset.playlistName);
        const index = Number(button.dataset.playlistIndex);
        if (!item || item.type !== 'manual') return;
        const members = [...item.members];
        const target = index + (button.dataset.playlistDirection === 'up' ? -1 : 1);
        if (target < 0 || target >= members.length) return;
        [members[index],members[target]] = [members[target],members[index]];
        updateManualPlaylist(item, members);
      });
      if (!$('playlistsDialog').open) $('playlistsDialog').showModal();
    }
    async function createFilterPlaylist() { await saveFilter(); openPlaylists(); }
    // ── F2: restore preview ────────────────────────────────────────────────
    // A restore replaces the library wholesale, so the button that starts one is
    // *built here, from a successful diff*, and nowhere else. There is no armed
    // state to inherit and no markup in index.html to fall back to: a failed diff
    // leaves the user with a retry and nothing else.
    let backupPreviewPath = '';

    function restoreFieldValue(value) {
      if (value === null || value === undefined || value === '') return '—';
      if (Array.isArray(value)) return value.map(item => String(item)).join(', ');
      if (typeof value === 'object') { try { return JSON.stringify(value); } catch { return String(value); } }
      return String(value);
    }

    function restoreSection(label, section, renderFields) {
        const total = Number(section?.total || 0);
        if (!total) return '';
        const rows = Array.isArray(section.rows) ? section.rows : [];
        const showing = t('backup.preview_showing', { shown: rows.length, total });
        const header = section.truncated
            ? `${escapeHtml(label)} · ${total} · ${escapeHtml(showing)}`
            : `${escapeHtml(label)} · ${total}`;
        return `<div class="timeline-group"><h3 class="timeline-date">${header}</h3>${rows.map(row => `<article class="timeline-entry"><div class="timeline-meta"><div class="timeline-name">${escapeHtml(row.name || row.game_id || '')}</div>${renderFields ? `<div class="tm-changes">${renderFields(row.fields)}</div>` : ''}</div></article>`).join('')}</div>`;
    }

    function renderRestoreFields(fields) {
        return Object.entries(fields || {}).map(([field, values]) => {
            const from = values && typeof values === 'object' ? values.from : null;
            const to = values && typeof values === 'object' ? values.to : null;
            return `<span class="tm-change"><strong>${escapeHtml(field)}</strong>: ${escapeHtml(restoreFieldValue(from))} → ${escapeHtml(restoreFieldValue(to))}</span>`;
        }).join('');
    }

    // Everything the user loses to a restore, and the settings line, which is the
    // one most people do not expect: restoring settings.json moves save paths and
    // emulator profiles too.
    function restoreNotes(result) {
        const restore = result.restore || {};
        const notes = [
            restoreSection(t('backup.preview_will_remove'), restore.will_remove, null),
            restoreSection(t('backup.preview_will_add'), restore.will_add, null),
            restoreSection(t('backup.preview_will_change'), restore.will_change, renderRestoreFields),
        ].filter(Boolean);
        if (!notes.length) notes.push(`<p class="muted">${escapeHtml(t('backup.preview_none'))}</p>`);

        const settings = result.settings || {};
        if (settings.restored) {
            const lines = [t('backup.preview_settings')];
            if (!settings.present) lines.push(t('backup.preview_settings_missing'));
            if (settings.redacted_secrets) lines.push(t('backup.preview_secrets_kept'));
            if (settings.would_change) lines.push(t('backup.preview_settings_changed', { count: (settings.keys_changed || []).length || 1 }));
            notes.push(`<div class="description" role="status">${escapeHtml(lines.join(' '))}</div>`);
        }
        return notes.join('');
    }

    function clearBackupPreview() {
        backupPreviewPath = '';
        const panel = $('backupPreview');
        if (!panel) return;
        panel.hidden = true;
        panel.innerHTML = '';
    }

    // The one function allowed to build the confirm button. It takes a diff, so a
    // caller with no diff has nothing to pass.
    function renderRestorePreview(path, result) {
        const panel = $('backupPreview');
        if (!panel) return;
        backupPreviewPath = path;
        panel.hidden = false;
        panel.innerHTML = `<h3>${escapeHtml(t('backup.preview_title'))}</h3>${restoreNotes(result)}<div class="dialog-actions"><button type="button" class="icon-button" data-restore-cancel>${escapeHtml(t('backup.preview_cancel'))}</button><button type="button" class="primary" data-restore-confirm>${escapeHtml(t('backup.confirm_restore'))}</button></div>`;
        panel.querySelector('[data-restore-cancel]').onclick = clearBackupPreview;
        panel.querySelector('[data-restore-confirm]').onclick = () => commitRestore();
    }

    function renderRestorePreviewFailed(path, message) {
        const panel = $('backupPreview');
        if (!panel) return;
        backupPreviewPath = '';
        panel.hidden = false;
        panel.innerHTML = `<div role="alert">${message ? `<p class="muted">${escapeHtml(message)}</p>` : ''}<p class="muted">${escapeHtml(t('backup.preview_failed'))}</p></div><div class="dialog-actions"><button type="button" class="icon-button" data-restore-cancel>${escapeHtml(t('backup.preview_cancel'))}</button><button type="button" class="icon-button" data-restore-retry="${escapeHtml(path)}">${escapeHtml(t('backup.preview_retry'))}</button></div>`;
        panel.querySelector('[data-restore-cancel]').onclick = clearBackupPreview;
        panel.querySelector('[data-restore-retry]').onclick = event => previewBackupRestore(event.currentTarget.dataset.restoreRetry);
    }

    async function previewBackupRestore(path) {
        const panel = $('backupPreview');
        if (!panel) return;
        backupPreviewPath = '';
        panel.hidden = false;
        panel.innerHTML = `<p class="muted" role="status">${escapeHtml(t('backup.preview_loading'))}</p>`;
        try {
            const result = await api(`/api/v2/backup/diff?archive=${encodeURIComponent(path)}`);
            renderRestorePreview(path, result);
        } catch (error) {
            renderRestorePreviewFailed(path, error.message || String(error));
        }
    }

    // Reached only from the button renderRestorePreview built, so a path here is a
    // path a diff just succeeded for.
    async function commitRestore() {
        if (!backupPreviewPath) return;
        const path = backupPreviewPath;
        const ok = await confirmAction({
            title: t('backup.title'),
            message: t('backup.preview_title'),
            consequence: t('backup.preview_consequence'),
        });
        if (!ok) return;
        try {
            let result = await api('/api/v2/backup/restore',{method:'POST',body:JSON.stringify({path})});
            if (result.job_id) {
              const job = await waitForJob(result.job_id);
              if (job?.state === 'error' || job?.state === 'cancelled' || job?.state === 'interrupted') {
                throw new Error(job.error || job.message || `Backup restore ${job.state}.`);
              }
              result = job?.result || result;
            }
            clearBackupPreview();
            await refresh();
            openBackups();
            notify(t('notify.settings.restored', {items: (result.restored || []).join(', ')}));
        } catch(error) { notify(error.message); }
    }

    async function openBackups() {
      try {
        clearBackupPreview();
        const result = await api('/api/backups');
        $('backupList').innerHTML = result.backups.length ? result.backups.map(item => `<div class="backup-item"><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.created || 'Unknown date')} · ${formatBytes(item.size)} · ${escapeHtml((Array.isArray(item.items) ? item.items : []).join(', ') || 'Unknown contents')}</small></div><button type="button" class="icon-button" data-restore-backup="${escapeHtml(item.path)}" ${item.invalid ? 'disabled' : ''}>${escapeHtml(t('backup.preview_changes'))}</button></div>`).join('') : '<p class="description">No backups have been created yet.</p>';
        document.querySelectorAll('[data-restore-backup]').forEach(button => button.onclick = () => previewBackupRestore(button.dataset.restoreBackup));
        if (!$('backupDialog').open) $('backupDialog').showModal();
      } catch(error) { notify(error.message); }
    }
    async function createNamedBackup() {
      try {
        let result = await api('/api/backup/create',{method:'POST',body:JSON.stringify({items:['library','settings','media','plugins','themes'],keep:7})});
        if (result.job_id) {
          const job = await waitForJob(result.job_id);
          if (job?.state === 'error' || job?.state === 'cancelled' || job?.state === 'interrupted') {
            throw new Error(job.error || job.message || `Backup ${job.state}.`);
          }
          result = job?.result || result;
        }
        notify(t('notify.settings.backup_saved', {name: result.name || ''}));
        openBackups();
      } catch(error) { notify(error.message); }
    }
    async function deletePlaylist(name) {
      const ok = await confirmAction({
        title: 'Delete playlist',
        message: `Delete playlist "${name}"?`,
      });
      if (!ok) return;
      try {
        await api('/api/playlists/delete',{method:'POST',body:JSON.stringify({name})});
        if (AppState.activePlaylist === name) AppState.activePlaylist = '';
        await refresh();
        notify(t('notify.settings.playlist_deleted'));
      } catch(error) { notify(error.message); }
    }
    async function backup() {
      try {
        let result = await api('/api/backup/create',{method:'POST',body:JSON.stringify({items:['library','settings','media','plugins','themes'],keep:7})});
        if (result.job_id) {
          const job = await waitForJob(result.job_id);
          if (job?.state === 'error' || job?.state === 'cancelled' || job?.state === 'interrupted') {
            throw new Error(job.error || job.message || `Backup ${job.state}.`);
          }
          result = job?.result || result;
        }
        notify(t('notify.settings.backup_saved', {name: result.name || ''}));
      } catch(error) { notify(error.message); }
    }
    function bulkAction() {
      if (!AppState.bulkMode) {
        AppState.bulkMode = true;
        selectedIds.clear();
        renderGrid();
        notify(t('notify.settings.select_then_edit'));
      } else if (selectedIds.size) {
        $('bulkForm').reset();
        $('bulkCount').textContent = `${selectedIds.size} game${selectedIds.size === 1 ? '' : 's'} selected. Only supplied values will change.`;
        if ($('bulkMigrateMediaLabel')) $('bulkMigrateMediaLabel').textContent = `Move media files for the ${selectedIds.size} selected game${selectedIds.size === 1 ? '' : 's'} when the platform changes`;
        $('bulkDialog').showModal();
      } else {
        AppState.bulkMode = false;
        renderGrid();
      }
    }
    if ($('addGamescopePreset')) $('addGamescopePreset').onclick = () => {
      const container = $('gamescopeCustomPresets');
      if (!container) return;
      const rows = [...container.querySelectorAll('[data-preset-row]')];
      if (rows.length >= 16) return notify(t('notify.settings.gamescope_limit'));
      // FE-94: the new row's id was the *number* of rows, so after deleting an
      // earlier row the next add reused an existing id. `querySelector` returned
      // that first row, and its delete button was rebound to the new one. Ids only
      // have to be unique; the collector reads the rows in DOM order.
      const rowId = String(rows.reduce((max, row) => Math.max(max, Number(row.dataset.presetRow) || 0), -1) + 1);
      container.insertAdjacentHTML('beforeend', gamescopePresetRow({}, rowId));
      const row = container.querySelector(`[data-preset-row="${rowId}"]`);
      const remove = row?.querySelector('.preset-delete');
      if (row && remove) remove.onclick = () => row.remove();
    };
    // ── Library export (1.8.0) ─────────────────────────────────────────────
    if ($('saveSteamCredentials')) $('saveSteamCredentials').onclick = async () => {
      const status = $('steamStatus');
      try {
        const body = { steam_id: $('steamId').value.trim() };
        if ($('steamApiKey').value.trim()) body.api_key = $('steamApiKey').value.trim();
        await api('/api/v2/integrations/steam', { method: 'POST', body: JSON.stringify(body) });
        $('steamApiKey').value = '';
        await refreshSteamStatus();
        notify(t('notify.steam.account_saved'));
      } catch (error) { if (status) status.textContent = error.message; notify(error.message); }
    };
    if ($('testSteamCredentials')) $('testSteamCredentials').onclick = async () => {
      const status = $('steamStatus');
      try {
        const result = await api('/api/v2/integrations/steam/test', { method: 'POST', body: '{}' });
        if (status) status.textContent = `Connected · ${result.games} owned games`;
      } catch (error) { if (status) status.textContent = error.message; notify(error.message); }
    };
    if ($('refreshSteamStats')) $('refreshSteamStats').onclick = async () => {
      const status = $('steamStatus');
      try {
        await api('/api/v2/integrations/steam/refresh', { method: 'POST', body: '{}' });
        if (status) status.textContent = 'Steam refresh queued';
      } catch (error) { if (status) status.textContent = error.message; notify(error.message); }
    };
    if ($('testScreenscraper')) $('testScreenscraper').onclick = async () => {
      const status = $('screenscraperStatus');
      try {
        const result = await api('/api/v2/screenscraper/test',{method:'POST',body:'{}'});
        const quota = result.user?.quota || result.user?.requeststoday || '';
        if (status) status.textContent = `Connected${quota ? ` · quota ${quota}` : ''}`;
        notify(t('notify.settings.screenscraper_ok'));
      } catch(error) {
        if (status) status.textContent = error.message;
        notify(error.message);
      }
    };
    if ($('testSteamgrid')) $('testSteamgrid').onclick = async () => {
      const status = $('steamgridStatus');
      try {
        await api('/api/v2/steamgrid/test',{method:'POST',body:'{}'});
        if (status) status.textContent = t('settings.steamgrid_connected');
        notify(t('settings.steamgrid_connected'));
      } catch(error) {
        if (status) status.textContent = error.message;
        notify(error.message);
      }
    };

    async function waitForExportJob(jobId) {
      for (let attempt = 0; attempt < 40; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 750));
        const page = await api('/api/v2/jobs?limit=100');
        const entry = (Array.isArray(page.jobs) ? page.jobs : []).find(job => job && job.job_id === jobId);
        if (!entry) continue;
        if (entry.state === 'done') return entry.result || {};
        if (entry.state === 'error') throw new Error(entry.error || 'Export failed');
      }
      throw new Error('Export timed out');
    }

    async function exportLibrary() {
      const status = $('exportStatus');
      const scope = $('exportScope').value;
      const scopeName = $('exportScopeName').value.trim();
      if ((scope === 'platform' || scope === 'playlist') && !scopeName) return notify(t('notify.settings.enter_export_name'));
      if ($('exportLibrary').disabled) return;
      $('exportLibrary').disabled = true;
      if (status) status.textContent = 'Exporting…';
      try {
        const queued = await api('/api/v2/library/export',{method:'POST',body:JSON.stringify({
          format:$('exportFormat').value,
          scope,
          scope_name:scopeName,
          include_media_paths:$('exportMediaPaths').checked,
        })});
        const result = await waitForExportJob(queued.job_id);
        if (status) status.textContent = `Exported ${result.count} games to ${result.file}`;
        notify(t('notify.settings.games_exported', {count: result.count}));
        const link = document.createElement('a');
        link.href = `/api/v2/library/export/download?file=${encodeURIComponent(result.file)}&token=${encodeURIComponent(token)}`;
        link.download = result.file;
        document.body.append(link);
        link.click();
        link.remove();
      } catch(error) {
        if (status) status.textContent = '';
        notify(error.message);
      } finally {
        $('exportLibrary').disabled = false;
      }
    }

    if ($('exportScope')) $('exportScope').onchange = () => {
      const needsName = ['platform', 'playlist'].includes($('exportScope').value);
      if ($('exportScopeName')) $('exportScopeName').hidden = !needsName;
    };
    if ($('exportLibrary')) $('exportLibrary').onclick = exportLibrary;

    let librarySyncPlan = null;
    function syncValue(value) {
      if (value === undefined) return '—';
      try { return JSON.stringify(value); } catch { return String(value); }
    }

    function syncConflictRows(plan) {
      return (plan?.changes || []).flatMap(change => (change.conflicts || []).map(row => ({...row, sync_key: change.sync_key})));
    }

    function renderLibrarySyncPlan(plan) {
      const results = $('librarySyncPreviewResults');
      const conflicts = $('librarySyncConflicts');
      const applyButton = $('librarySyncApply');
      if (!results || !conflicts) return;
      const counts = plan?.counts || {};
      const changes = Array.isArray(plan?.changes) ? plan.changes : [];
      const conflictRows = syncConflictRows(plan);
      results.innerHTML = `<h4>${escapeHtml(t('settings.library_sync_preview_ready'))}</h4><p class="description">${escapeHtml(t('settings.library_sync_counts', {additions:counts.additions || 0, updates:counts.updates || 0, deletions:counts.deletions || 0, conflicts:counts.conflicts || 0}))}</p>${changes.length ? `<div class="facts">${changes.slice(0, 50).map(change => `<div class="fact"><strong>${escapeHtml(change.action || 'change')}</strong><span>${escapeHtml(change.remote?.name || change.local?.name || change.sync_key || '')}</span></div>`).join('')}</div>` : `<p class="description">${escapeHtml(t('settings.library_sync_no_changes'))}</p>`}`;
      results.hidden = false;
      conflicts.innerHTML = conflictRows.length ? `<h4>${escapeHtml(t('settings.library_sync_conflicts'))}</h4><p class="description">${escapeHtml(t('settings.library_sync_conflicts_description'))}</p><div class="form-grid">${conflictRows.slice(0, 50).map((row, index) => {
        const alternatives = Array.isArray(row.alternatives) && row.alternatives.length ? row.alternatives : [
          {choice: 'local', value: row.local}, {choice: 'remote', value: row.remote},
        ];
        const options = alternatives.map((alternative, alternativeIndex) => {
          const label = alternativeIndex === 0 ? t('settings.library_sync_keep_local') : (alternativeIndex === 1 ? t('settings.library_sync_keep_remote') : `${t('settings.library_sync_keep_remote')} ${alternativeIndex + 1}`);
          return `<option value="${escapeHtml(alternative.choice || `alternative:${alternativeIndex}`)}">${escapeHtml(label)}: ${escapeHtml(syncValue(alternative.value))}</option>`;
        }).join('');
        return `<label class="field wide"><span>${escapeHtml(row.sync_key)} · ${escapeHtml(row.field)}</span><select data-library-sync-conflict="${index}"><option value="">${escapeHtml(t('settings.library_sync_conflicts'))}</option>${options}</select></label>`;
      }).join('')}</div>` : '';
      conflicts.hidden = !conflictRows.length;
      if (applyButton) applyButton.disabled = !changes.length;
    }

    async function saveLibrarySyncSettings() {
      const folder = $('cloudFolder')?.value.trim() || '';
      if ($('librarySyncEnabled')?.checked && !folder) throw new Error(t('settings.library_sync_folder_required'));
      AppState.appSettings = await api('/api/settings', {method:'POST', body:JSON.stringify({
        cloud_folder: folder,
        library_sync_enabled: Boolean($('librarySyncEnabled')?.checked),
      })});
    }

    async function previewLibrarySync() {
      const status = $('librarySyncStatus');
      const button = $('librarySyncPreview');
      if (button) button.disabled = true;
      try {
        await saveLibrarySyncSettings();
        librarySyncPlan = await api('/api/v2/library/sync/preview', {method:'POST', body:'{}'});
        renderLibrarySyncPlan(librarySyncPlan);
        if (status) status.textContent = t('settings.library_sync_preview_complete');
      } catch (error) {
        librarySyncPlan = null;
        if (status) status.textContent = error.message;
        notify(error.message);
      } finally {
        if (button) button.disabled = false;
      }
    }

    function selectedLibrarySyncConflicts() {
      const rows = syncConflictRows(librarySyncPlan);
      const choices = {};
      document.querySelectorAll('[data-library-sync-conflict]').forEach(select => {
        const row = rows[Number(select.dataset.librarySyncConflict)];
        if (!row || !select.value) return;
        const choiceKey = row.conflict_id || row.field;
        choices[row.sync_key] = {...choices[row.sync_key], [choiceKey]: select.value};
      });
      return choices;
    }

    async function applyLibrarySync() {
      if (!librarySyncPlan) return;
      const status = $('librarySyncStatus');
      const button = $('librarySyncApply');
      if (button) button.disabled = true;
      try {
        await saveLibrarySyncSettings();
        const result = await api('/api/v2/library/sync/apply', {method:'POST', body:JSON.stringify({plan:librarySyncPlan, conflicts:selectedLibrarySyncConflicts()})});
        if (result.conflicts?.length) {
          if (status) status.textContent = t('settings.library_sync_conflicts_remaining', {count:result.conflicts.length});
        } else {
          if (status) status.textContent = t('settings.library_sync_applied', {count:result.applied || 0});
          librarySyncPlan = null;
          if ($('librarySyncPreviewResults')) $('librarySyncPreviewResults').hidden = true;
          if ($('librarySyncConflicts')) $('librarySyncConflicts').hidden = true;
          await refresh();
        }
      } catch (error) {
        if (status) status.textContent = error.message;
        notify(error.message);
      } finally {
        if (button) button.disabled = !librarySyncPlan;
      }
    }

    async function publishLibrarySync() {
      const status = $('librarySyncStatus');
      const button = $('librarySyncPublish');
      if (button) button.disabled = true;
      try {
        await saveLibrarySyncSettings();
        const result = await api('/api/v2/library/sync/publish', {method:'POST', body:JSON.stringify({protocol:'v3'})});
        if (status) status.textContent = t('settings.library_sync_published', {count:result.published || 0});
      } catch (error) {
        if (status) status.textContent = error.message;
        notify(error.message);
      } finally {
        if (button) button.disabled = false;
      }
    }

    if ($('librarySyncPreview')) $('librarySyncPreview').onclick = previewLibrarySync;
    if ($('librarySyncApply')) $('librarySyncApply').onclick = applyLibrarySync;
    if ($('librarySyncPublish')) $('librarySyncPublish').onclick = publishLibrarySync;

    $('settingsForm').onsubmit = async event => {
      event.preventDefault();
      try {
        if (!(await validateControllerMap()) || !validateKeyboardMap()) return;
        await saveEmumoviesSettings().catch(() => {});
        const settingsPayload = collectSettings();
        AppState.appSettings = await api('/api/settings',{method:'POST',body:JSON.stringify(settingsPayload)});
        const museumPin = $('museumKioskPin')?.value.trim() || '';
        if (museumPin) {
          const kiosk = await api('/api/v2/arcade/kiosk/pin', {method:'POST', body:JSON.stringify({pin:museumPin, enabled:Boolean(settingsPayload.museum_kiosk_enabled)})});
          AppState.appSettings.museum_kiosk_enabled = kiosk.enabled;
          AppState.appSettings.museum_kiosk_pin_set = kiosk.pin_set;
          $('museumKioskPin').value = '';
        }
        $('settingsDialog').close();
        stopControllerBench();
        notify(t('notify.settings.saved'));
        applyLibraryMusic();
        syncPointerNavigator();
        applySidebarVisibility();
        renderGrid();
      } catch(error) { notify(error.message); }
    };
    if ($('clearMuseumKioskPin')) $('clearMuseumKioskPin').onclick = async () => {
      try {
        const kiosk = await api('/api/v2/arcade/kiosk/pin', {method:'POST', body:JSON.stringify({clear:true, enabled:Boolean($('museumKioskEnabled')?.checked)})});
        AppState.appSettings.museum_kiosk_pin_set = kiosk.pin_set;
        if ($('museumKioskPin')) $('museumKioskPin').value = '';
        notify(t('notify.settings.museum_pin_cleared'));
      } catch(error) { notify(error.message); }
    };
    $('settingsDialog').addEventListener('close', stopControllerBench);
    // FE-132: the capture listener outlives the dialog unless the close disarms it.
    $('settingsDialog').addEventListener('close', resetKeyboardCapture);
    $('settingsDialog').addEventListener('close', stopImportProgressPolling);
    $('scanWatched').onclick = async () => {
      try {
        const settingsPayload = collectSettings();
        AppState.appSettings = await api('/api/settings',{method:'POST',body:JSON.stringify(settingsPayload)});
        const started = await api('/api/v2/import/run',{method:'POST',body:JSON.stringify({
          mode:'watch',
          relink_mode:settingsPayload.relink_moved_on_import,
          inspect_archives:settingsPayload.inspect_archives_on_import,
        })});
        showSettingsCategory('imports');
        renderImportProgress({
          active:true,
          job_id:started.job_id || null,
          mode:'watch',
          state:'queued',
          phase:'scanning',
          source_path:(started.sources || [])[0] || '',
          current_path:'',
          current_title:'',
          current:0,
          total:0,
          added:0,
          relinked:0,
          skipped:0,
          ambiguous:0,
          errors:0,
          sources:started.sources || [],
          relinked_items:[],
          pending_relinks:[],
          ambiguous_relinks:[],
        });
        $('importProgressPanel')?.scrollIntoView({behavior:'auto',block:'nearest'});
        notify(t('notify.settings.watch_scan_started'));
        await refreshImportProgress();
      } catch(error) { notify(error.message); }
    };
    if ($('aboutSupport')) $('aboutSupport').onclick = () => nativeOpenExternal('https://www.buymeacoffee.com/haydenopenbox');
    if ($('memoriesImportNow')) $('memoriesImportNow').onclick = async () => {
      try {
        AppState.appSettings = await api('/api/settings',{method:'POST',body:JSON.stringify(collectSettings())});
        const started = await api('/api/v2/memories/import',{method:'POST',body:'{}'});
        if (started.enabled === false) { notify(t('settings.memories_import_disabled')); return; }
        const statusEl = $('memoriesImportStatus');
        if (statusEl) statusEl.textContent = t('settings.memories_import_running');
        for (let attempt = 0; attempt < 120; attempt += 1) {
          await new Promise(resolve => setTimeout(resolve, 1000));
          const status = await api('/api/v2/memories/status');
          const jobState = status.job?.state || '';
          if (jobState === 'done' || jobState === 'error' || jobState === 'cancelled') {
            const added = status.job?.added ?? 0;
            // FE-93: `error` and `cancelled` fell through to the same
            // "… screenshots imported" line, so a dead import read as a success.
            const text = jobState === 'done'
              ? t('settings.memories_import_done', {added})
              : t(jobState === 'cancelled' ? 'settings.memories_import_cancelled' : 'settings.memories_import_failed');
            if (statusEl) statusEl.textContent = text;
            notify(text);
            return;
          }
        }
        notify(t('settings.memories_import_running'));
      } catch(error) { notify(error.message); }
    };
    initLibraryStorage();
    initCompatReport();
    $('removeSteamGames').onclick = async () => {
      const ok = await confirmAction({
        title: t('settings.steam_trash_title'),
        message: t('settings.steam_trash_message'),
        consequence: t('settings.steam_trash_consequence'),
      });
      if (!ok) return;
      try {
        const result = await api('/api/games/delete-steam',{method:'POST',body:'{}'});
        AppState.selectedId = null;
        await refresh();
        if (!result.removed && !result.left) notify(t('notify.settings.steam_none'));
        else if (result.left) notify(t('notify.settings.steam_trash_overflow', {count: result.left}));
        else notify(t('notify.settings.steam_trashed', {count: result.removed}));
      } catch(error) { notify(error.message); }
    };
    $('copyDiagnosticLog').onclick = async () => {
      try {
        const preview = await api('/api/diagnostic');
        // FE-133: `/api/diagnostic` returns `report` as an already-serialised JSON
        // string, so stringifying the envelope again escaped it a second time --
        // the copied text was one line of `{\"version\":\"3.2.1\",\n ...}` instead
        // of the report. Parse it back so the preview and the clipboard carry the
        // report itself.
        let report = preview?.report;
        if (typeof report === 'string') {
          try { report = JSON.parse(report); } catch { /* keep the raw text as-is */ }
        }
        const text = typeof report === 'string' ? report : JSON.stringify({ ...preview, report }, null, 2);
        const ok = await confirmAction({
          title: 'Copy diagnostic summary',
          message: 'Review this redacted preview before copying. It excludes secrets and the full log.',
          consequence: text.length > 1200 ? `${text.slice(0, 1200)}\n…` : text,
        });
        if (!ok) return;
        const copy = document.createElement('textarea');
        copy.value = text;
        document.body.append(copy);
        copy.select();
        document.execCommand('copy');
        copy.remove();
        notify(t('notify.settings.diagnostic_copied'));
      } catch(error) { notify(error.message); }
    };
    $('syncCloud').onclick = async () => {
      try {
        AppState.appSettings = await api('/api/settings',{method:'POST',body:JSON.stringify(collectSettings())});
        let result = await api('/api/cloud/sync',{method:'POST',body:'{}'});
        if (result.job_id) {
          const job = await waitForJob(result.job_id);
          if (job?.state === 'error' || job?.state === 'cancelled' || job?.state === 'interrupted') {
            throw new Error(job.error || job.message || `Cloud sync ${job.state}.`);
          }
          result = job?.result || result;
        }
        $('cloudStatus').textContent = `${AppState.appSettings.cloud_sync_beta ? 'Statistics sync (beta)' : 'Statistics sync'} · Synced ${result.games ?? 0} games, merged ${result.merged ?? 0} remote changes`;
        await refresh();
      } catch(error) {
        $('cloudStatus').textContent = `${AppState.appSettings.cloud_sync_beta ? 'Statistics sync (beta)' : 'Statistics sync'} · Sync failed: ${error.message}`;
        notify(error.message);
      }
    };
    $('checkUpdate').onclick = async () => {
      try {
        $('updateStatus').textContent = 'Checking the verified GitHub release channel...';
        AppState.pendingUpdate = await api('/api/update');
        $('updateStatus').textContent = AppState.pendingUpdate.available ? `OpenBox ${AppState.pendingUpdate.latest} is available. ${AppState.pendingUpdate.notes || ''}` : `OpenBox ${AppState.pendingUpdate.current} is current.`;
        $('installUpdate').hidden = !AppState.pendingUpdate.available;
      } catch(error) { $('updateStatus').textContent = error.message; }
    };
    $('installUpdate').onclick = async () => {
      if (!AppState.pendingUpdate?.available) return;
      const ok = await confirmAction({
        title: 'Install update',
        message: `Install OpenBox ${AppState.pendingUpdate.latest}?`,
        consequence: 'The current AppImage will be retained as a backup.',
      });
      if (!ok) return;
      try {
        $('installUpdate').disabled = true;
        let result = await api('/api/update/install',{method:'POST',body:'{}'});
        if (result.job_id) {
          const job = await waitForJob(result.job_id);
          if (job?.state === 'error' || job?.state === 'cancelled' || job?.state === 'interrupted') {
            throw new Error(job.error || job.message || `Update ${job.state}.`);
          }
          result = job?.result || result;
        }
        $('updateStatus').textContent = `OpenBox ${result.installed || AppState.pendingUpdate.latest || ''} installed. Restart OpenBox to use it.${result.backup ? ` Backup: ${result.backup}` : ''}`;
        $('installUpdate').hidden = true;
      } catch(error) { $('updateStatus').textContent = error.message; }
      finally { $('installUpdate').disabled = false; }
    };
    $('installDesktop').onclick = async () => {
      try {
        const result = await api('/api/desktop/install',{method:'POST',body:'{}'});
        notify(t('notify.settings.shortcut_installed', {path: result.desktop}));
      } catch(error) { notify(error.message); }
    };
    $('profilesForm').onsubmit = async event => {
      event.preventDefault();
      const profiles = {};
      $('profilesText').value.split('\n').forEach(line => {
        const split = line.indexOf('=');
        if (split > 0) profiles[line.slice(0,split).trim()] = line.slice(split + 1).trim();
      });
      try {
        const result = await api('/api/profiles',{method:'POST',body:JSON.stringify({profiles})});
        try { await api('/api/perf_profiles',{method:'POST',body:JSON.stringify({perf_profiles:perfDraft})}); } catch(error) { notify(error.message); }
        $('profilesDialog').close();
        notify(`${result.saved} emulator profiles saved`);
      } catch(error) { notify(error.message); }
    };
    $('themesForm').onsubmit = async event => {
      event.preventDefault();
      try { await api('/api/themes/select',{method:'POST',body:JSON.stringify({name:$('themeSelect').value,platform:$('themeScope').value})}); $('themesDialog').close(); await loadTheme(true); notify(t('notify.settings.theme_applied')); } catch(error) { notify(error.message); }
    };
    $('achievementsForm').onsubmit = async event => {
      event.preventDefault();
      try {
        const result = await api('/api/ra/settings',{method:'POST',body:JSON.stringify({username:$('raUsername').value,api_key:$('raApiKey').value})});
        $('achievementsDialog').close();
        await refresh();
        notify(t('notify.settings.connected', {name: result.username}));
      } catch(error) { notify(error.message); }
    };
    $('browsePluginCatalog').onclick = () => { $('pluginTabBrowse').click(); };
    $('installPlugin').onclick = async () => {
      const path = await nativePickFile('Absolute path of the plugin directory or ZIP package');
      if (!path) return;
      try {
        const result = await api('/api/plugins/install',{method:'POST',body:JSON.stringify({path})});
        await openPlugins();
        await maybePromptPluginPermissions(result.plugin.id);
        notify(`${result.plugin.name} ${result.plugin.updated ? 'updated' : 'installed'}`);
      } catch(error) { notify(error.message); }
    };
    $('importTheme').onclick = async () => {
      const path = await nativePickFile('Enter the absolute path of a CSS theme file.');
      if (!path) return;
      try { await api('/api/themes/import',{method:'POST',body:JSON.stringify({path})}); await openThemes(); notify(t('notify.settings.theme_imported')); } catch(error) { notify(error.message); }
    };
    $('dedupeButton').onclick = async () => {
      // The merge dialog supersedes the old blind dedupe: it previews the
      // primary record and every field union, and moves duplicates to Trash.
      closeDialog($('healthDialog'));
      openDuplicatesDialog();
    };
    let featureMode = '';
    async function openFeature(mode) {
      featureMode = mode;
      $('featureDialogTitle').textContent = mode === 'queue' ? 'Play Queue' : mode === 'tags' ? 'Tags' : mode === 'notifications' ? 'Notifications' : 'Webhook Settings';
      const content = $('featureContent');
      try {
        if (mode === 'queue') {
          const result = await api('/api/queue');
          content.innerHTML = `<div class="extras"><button class="primary" type="button" id="queueAdvance">Play next</button><button class="icon-button" type="button" id="queueAdd">Add selected game</button></div><div class="emulator-list">${(result.queue || []).map(item => `<div class="detail-card"><strong>${escapeHtml(item.name)}</strong><p class="description">${escapeHtml(item.platform || '')}${item.note ? ` · ${escapeHtml(item.note)}` : ''}</p><button type="button" class="icon-button" data-queue-remove="${escapeHtml(item.game_id)}">Remove</button></div>`).join('') || '<p class="description">Queue is empty.</p>'}</div>`;
          $('queueAdvance').onclick = async () => { try { await api('/api/queue',{method:'POST',body:JSON.stringify({action:'advance'})}); notify(t('notify.settings.queue_advanced')); openFeature('queue'); } catch (error) { notify(error.message); } };
          $('queueAdd').onclick = async () => { if (AppState.selectedId === null) return notify(t('notify.settings.select_game_first')); const game = AppState.games.find(item => item.id === AppState.selectedId); if (!game) return notify(t('notify.settings.selected_not_found')); try { await api('/api/queue',{method:'POST',body:JSON.stringify({action:'enqueue',game_ids:[game.game_id]})}); notify(t('notify.settings.added_to_queue')); openFeature('queue'); } catch (error) { notify(error.message); } };
          // FE-134: a rejected remove left an unhandled rejection and no message.
          document.querySelectorAll('[data-queue-remove]').forEach(button => button.onclick = async () => {
            try {
              await api('/api/queue',{method:'POST',body:JSON.stringify({action:'remove',game_ids:[button.dataset.queueRemove]})});
              openFeature('queue');
            } catch (error) { notify(error.message); }
          });
        } else if (mode === 'tags') {
          const result = await api('/api/tags');
          content.innerHTML = `<p class="description">Select a game, then add or replace its tags.</p><div class="platforms">${(result.tags || []).map(item => `<button type="button" class="platform" data-tag-filter="${escapeHtml(item.tag)}">${escapeHtml(item.tag)} (${item.count})</button>`).join('') || '<span class="description">No tags yet.</span>'}</div><div class="extras"><input id="featureTagInput" placeholder="comma-separated tags"><button type="button" class="primary" id="saveFeatureTags">Save tags on selected game</button></div>`;
          document.querySelectorAll('[data-tag-filter]').forEach(button => button.onclick = () => { $('sidebarSearch').value = `tag:${button.dataset.tagFilter}`; $('featureDialog').close(); render(); });
          $('saveFeatureTags').onclick = async () => { if (AppState.selectedId === null) return notify(t('notify.settings.select_game_first')); const game = AppState.games.find(item => item.id === AppState.selectedId); if (!game) return notify(t('notify.settings.selected_not_found')); const tags = $('featureTagInput').value.split(',').map(value => value.trim()).filter(Boolean); try { await api('/api/tags',{method:'POST',body:JSON.stringify({ids:[game.game_id],tags})}); await refresh(); openFeature('tags'); notify(t('notify.settings.tags_saved')); } catch (error) { notify(error.message); } };
        } else if (mode === 'notifications') {
          const result = await api('/api/notifications');
          content.innerHTML = `<div class="extras"><button type="button" class="primary" id="readNotifications">Mark all read</button><button type="button" class="icon-button" id="clearNotifications">Clear</button></div>${(result.notifications || []).map(item => { const notice = localizedNotification(item); return `<div class="detail-card"><strong>${escapeHtml(notice.title)}</strong><p class="description">${escapeHtml(notice.body)}<br>${escapeHtml(item.created_at)}</p></div>`; }).join('') || '<p class="description">No notifications.</p>'}`;
          const updateUnreadBadge = unread => {
            AppState.unreadNotifications = Number(unread) || 0;
            const button = $('notificationsButton');
            if (button) {
              button.dataset.unread = String(AppState.unreadNotifications);
              button.setAttribute('aria-label', AppState.unreadNotifications ? `${t('tools.notifications')} (${AppState.unreadNotifications})` : t('tools.notifications'));
            }
          };
          // FE-134: both buttons awaited a POST with no catch, so a failed
          // mark-read or clear did nothing visible and logged an unhandled rejection.
          $('readNotifications').onclick = async () => {
            try {
              const result = await api('/api/notifications',{method:'POST',body:JSON.stringify({action:'read'})});
              updateUnreadBadge(result.unread);
              openFeature('notifications');
            } catch (error) { notify(error.message); }
          };
          $('clearNotifications').onclick = async () => {
            try {
              const result = await api('/api/notifications',{method:'POST',body:JSON.stringify({action:'clear'})});
              updateUnreadBadge(result.unread);
              openFeature('notifications');
            } catch (error) { notify(error.message); }
          };
        } else {
          const result = await api('/api/webhooks');
          const current = (result.webhooks || [])[0] || {};
          content.innerHTML = `<label class="field wide"><span>Webhook URL</span><input id="webhookUrl" value="${escapeHtml(current.url || '')}" placeholder="https://example.com/webhook"></label><label class="field"><span>Secret</span><input id="webhookSecret" type="password" value="${escapeHtml(current.secret || '')}" placeholder="Optional signature secret"></label><label class="field wide"><span>Events (comma separated)</span><input id="webhookEvents" value="${escapeHtml((current.events || ['session.started','session.stopped']).join(', '))}" placeholder="session.started, session.stopped"></label><div class="extras"><button type="button" class="primary" id="saveWebhook">Save webhook</button><button type="button" class="icon-button" id="testWebhook">Test webhook</button></div>`;
          $('saveWebhook').onclick = async () => { try { await api('/api/webhooks',{method:'POST',body:JSON.stringify({webhooks:[{...current,url:$('webhookUrl').value.trim(),secret:$('webhookSecret').value,events:$('webhookEvents').value.split(',').map(value => value.trim()).filter(Boolean),enabled:true}]})}); notify(t('notify.settings.webhook_saved')); openFeature('webhooks'); } catch (error) { notify(error.message); } };
          $('testWebhook').onclick = async () => { try { const testResult = await api('/api/webhooks/test',{method:'POST',body:JSON.stringify({url:$('webhookUrl').value.trim(),secret:$('webhookSecret').value,events:['session.started']})}); notify(testResult.ok ? 'Webhook test succeeded' : testResult.error); } catch (error) { notify(error.message); } };
        }
        if (!$('featureDialog').open) $('featureDialog').showModal();
      } catch (error) { notify(error.message); }
    }

export { filterSettings, completeWelcome, maybeShowWelcome, collectSettings, saveEmumoviesSettings, shuttingDown, gracefulShutdown, openSettings, openProfiles, renderEmulators, watchEmulator, watchInstallAll, perfDraft, loadTheme, openThemes, openAchievements, openPlugins, renderJobsPanel, health, savePreset, saveFilter, saveManualPlaylist, createManualPlaylist, addGamesToPlaylist, updateManualPlaylist, openPlaylists, createFilterPlaylist, openBackups, createNamedBackup, deletePlaylist, backup, bulkAction, featureMode, openFeature, startControllerBench, stopControllerBench };
