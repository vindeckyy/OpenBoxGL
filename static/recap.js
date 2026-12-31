/* Session recap card (S2 + 3.2 Package D/C2).
   Renders the recap payload emitted as the "session.recap" SSE event after
   finish_session commits, or fetched from GET /api/v2/sessions/recap.
   - Displays truthful checkpoint, Save Vault, and ZIP backup outcomes (never
     claiming saved while a backup job is still running).
   - Tracks running save jobs via savevault.js::trackRecapSaveJob (when present)
     or Activity SSE + /api/v2/jobs fallback, updating ONLY this launch's recap.
   - Offers "Leave a bookmark" (local note-only Moment with explicit capture:false
     & resume_state:false, or "Keep this checkpoint" ONLY when capture belongs to
     this exact game + launch_id), preserving reminder text on errors and reusing
     the saved moment_id on retry-pin so no duplicate Moment is created.
*/
import { $, escapeHtml, duration } from './util.js';
import { api, notify, AppState } from './state.js';
import { subscribe } from './events.js';
import { t } from './i18n.js';
import { openDialog, closeDialog } from './dialogs.js';
import { updateGameStatus, pinGameToContinue, isRestrictedContext } from './library.js';
import { openSaveHistory } from './sessions.js';
import {
  formatShortShelfDate,
  normalizeRecapOutcome,
  recapCheckpointForLaunch,
} from './continue_shelf.js';
import { consumeGamepadButtons } from './gamepad.js';

const PROGRESS_ACTIONS = [
  { value: 'Playing', label: 'dialog.progress_playing' },
  { value: 'Beaten', label: 'dialog.progress_beaten' },
  { value: 'Completed', label: 'dialog.progress_completed' },
  { value: 'Mastered', label: 'dialog.progress_mastered' },
];
let _lastShownLaunchId = '';
let _activeRecapLaunchId = '';
let _captureHooks = null;
let _activeJobUnsubs = [];
let _recapProbeController = null;

function recapEnabled() {
  if (!AppState.appSettings) return true;
  if (AppState.appSettings.session_recap_enabled === false) return false;
  if (AppState.appSettings.track_session_history === false) return false;
  if (AppState.appSettings.history_enabled === false) return false;
  return true;
}

function _esc(value) {
  return escapeHtml(String(value ?? ''));
}

function _findGame(payload) {
  return AppState.games.find(item => item.game_id === payload.game_id) || null;
}

function _cleanupRecapListeners() {
  for (const unsub of _activeJobUnsubs) {
    try { unsub(); } catch { /* already closed */ }
  }
  _activeJobUnsubs = [];
  _recapProbeController?.abort();
  _recapProbeController = null;
}

async function _captureSupport() {
  // Resolve once per page load; absent surfaces keep their buttons hidden.
  if (_captureHooks) return _captureHooks;
  const hooks = { moment: null, clip: null, trackSaveJob: null };
  try {
    const mod = await import('./moments.js');
    if (mod && typeof mod.captureMoment === 'function') hooks.moment = mod.captureMoment;
  } catch { /* moments.js not shipped yet */ }
  try {
    const sv = await import('./savevault.js');
    if (sv && typeof sv.trackRecapSaveJob === 'function') hooks.trackSaveJob = sv.trackRecapSaveJob;
  } catch { /* pre-merge fallback uses built-in SSE + jobs lookup */ }
  const clip = window.OpenBoxClip;
  if (clip && typeof clip.capture === 'function') hooks.clip = clip.capture.bind(clip);
  _captureHooks = hooks;
  return hooks;
}

function _stat(label, value) {
  return `<div class="recap-stat"><small>${_esc(label)}</small><span>${_esc(value)}</span></div>`;
}

function _outcomeTone(status) {
  if (status === 'saved') return 'is-ok';
  if (status === 'running') return 'is-running';
  if (status === 'partial' || status === 'skipped' || status === 'no_saves' || status === 'cancelled') return 'is-warn';
  if (status === 'failed') return 'is-error';
  return 'is-muted';
}

function _checkpointLabel(outcome) {
  if (!outcome) return '';
  if (outcome.status === 'saved') {
    if (!outcome.fromThisLaunch) return t('recap.checkpoint_older');
    const at = formatShortShelfDate(outcome.capturedAt);
    return at ? t('recap.checkpoint_saved_at', { time: at }) : t('recap.checkpoint_saved');
  }
  if (outcome.status === 'failed') return t('recap.checkpoint_failed');
  if (outcome.status === 'skipped') return t('recap.checkpoint_skipped');
  if (outcome.status === 'unknown') return t('recap.checkpoint_unknown');
  return '';
}

function _vaultLabel(outcome) {
  if (!outcome) return '';
  const map = {
    running: 'recap.vault_running',
    saved: 'recap.vault_saved',
    no_saves: 'recap.vault_no_saves',
    partial: 'recap.vault_partial',
    failed: 'recap.vault_failed',
    cancelled: 'recap.vault_cancelled',
    skipped: 'recap.vault_skipped',
    unknown: 'recap.vault_unknown',
  };
  return map[outcome.status] ? t(map[outcome.status]) : '';
}

function _zipLabel(outcome) {
  if (!outcome) return '';
  const map = {
    running: 'recap.zip_running',
    saved: 'recap.zip_saved',
    no_saves: 'recap.zip_no_saves',
    partial: 'recap.zip_partial',
    failed: 'recap.zip_failed',
    cancelled: 'recap.zip_cancelled',
    skipped: 'recap.zip_skipped',
    unknown: 'recap.zip_unknown',
  };
  return map[outcome.status] ? t(map[outcome.status]) : '';
}

function _renderOutcomeRow(kind, outcome, game, launchId) {
  if (!outcome || outcome.status === 'off') return '';
  const label = kind === 'checkpoint'
    ? _checkpointLabel(outcome)
    : kind === 'vault'
      ? _vaultLabel(outcome)
      : _zipLabel(outcome);
  if (!label) return '';
  const tone = _outcomeTone(outcome.status);
  const reason = outcome.reason ? `<small class="recap-outcome-reason">${_esc(outcome.reason)}</small>` : '';
  const historyBtn = kind === 'vault' && outcome.status === 'saved' && game && !isRestrictedContext()
    ? `<button type="button" class="icon-button recap-history-btn" data-recap-save-history="${_esc(outcome.snapshotId || '')}" data-recap-launch="${_esc(launchId)}">${_esc(t('recap.view_save_history'))}</button>`
    : '';
  return `<div class="recap-outcome ${tone}" data-recap-outcome="${_esc(kind)}"><span class="recap-outcome-label">${_esc(label)}</span>${reason}${historyBtn}</div>`;
}

function _renderOutcomes(payload, game) {
  const launchId = String(payload.launch_id || '');
  const checkpoint = normalizeRecapOutcome(payload.checkpoint, { legacyReady: Boolean(payload.resume_state_available) });
  const vault = normalizeRecapOutcome(payload.vault);
  const zipBackup = normalizeRecapOutcome(payload.zip_backup);
  const rows = [
    _renderOutcomeRow('checkpoint', checkpoint, game, launchId),
    _renderOutcomeRow('vault', vault, game, launchId),
    _renderOutcomeRow('zip_backup', zipBackup, game, launchId),
  ].filter(Boolean);
  if (!rows.length) return '';
  return `<div class="recap-section" id="recapOutcomesSection"><small class="recap-label">${_esc(t('recap.outcomes_label'))}</small><div class="recap-outcomes" id="recapOutcomesList" aria-live="polite">${rows.join('')}</div></div>`;
}

function _fallbackTrackSaveJob(jobId, kind, { launchId, onUpdate }) {
  let stopped = false;
  const resolveJob = job => {
    if (!job || typeof job !== 'object') return null;
    const state = String(job.state || '').toLowerCase();
    const res = job.result && typeof job.result === 'object' ? job.result : {};
    const counts = res.counts && typeof res.counts === 'object' ? res.counts : {};
    const errCount = Number(counts.error || 0);
    if (state === 'queued' || state === 'running' || state === 'cancelling') {
      return { status: 'running', job_id: jobId };
    }
    if (state === 'cancelled') {
      return { status: 'cancelled', job_id: jobId, reason: job.error?.message || '' };
    }
    if (state === 'error' || state === 'interrupted') {
      return { status: 'failed', job_id: jobId, reason: job.error?.message || '' };
    }
    if (state === 'partial' || errCount > 0) {
      return { status: 'partial', job_id: jobId, snapshot_id: res.snapshot_id || null, reason: job.error?.message || '' };
    }
    if (state === 'done') {
      if (res.truncated && (!res.counts || typeof res.counts !== 'object' || Object.keys(res.counts).length === 0)) {
        return { status: 'unknown', job_id: jobId };
      }
      if (res.no_saves || res.status === 'no_saves') {
        return { status: 'no_saves', job_id: jobId };
      }
      return {
        status: 'saved',
        job_id: jobId,
        snapshot_id: res.snapshot_id || res.id || null,
        backup: res.backup || null,
        captured_at: job.finished_at || null,
        from_this_launch: true,
      };
    }
    return { status: 'unknown', job_id: jobId };
  };
  const check = async () => {
    if (stopped || _activeRecapLaunchId !== launchId) return;
    try {
      const data = await api('/api/v2/jobs?limit=100');
      if (stopped || _activeRecapLaunchId !== launchId) return;
      const job = data.job || (Array.isArray(data.jobs) ? data.jobs.find(j => j.job_id === jobId) : null);
      const outcome = resolveJob(job);
      if (outcome) onUpdate(outcome);
      if (outcome && outcome.status !== 'running') cleanup();
    } catch { /* keep waiting for SSE */ }
  };
  const unsub = subscribe(['job.progress', 'job.finished', 'job.interrupted'], event => {
    if (stopped || _activeRecapLaunchId !== launchId) return;
    let data;
    try { data = JSON.parse(event.data); } catch { return; }
    if (String(data?.job_id || '') !== jobId) return;
    const outcome = resolveJob(data);
    if (outcome) onUpdate(outcome);
    if (outcome && outcome.status !== 'running') cleanup();
    else check();
  });
  const timer = setInterval(check, 2000);
  const cleanup = () => {
    stopped = true;
    clearInterval(timer);
    try { unsub(); } catch { /* noop */ }
  };
  check();
  return cleanup;
}

function _startOutcomeTrackers(payload, game, hooks) {
  const launchId = String(payload.launch_id || '');
  const attach = (kind, raw) => {
    const normalized = normalizeRecapOutcome(raw);
    if (!normalized || normalized.status !== 'running' || !normalized.jobId) return;
    const onUpdate = nextRaw => {
      if (_activeRecapLaunchId !== launchId) return;
      const next = normalizeRecapOutcome(nextRaw);
      const host = $('recapOutcomesList');
      if (!host || !next) return;
      const existing = host.querySelector(`[data-recap-outcome="${kind}"]`);
      const html = _renderOutcomeRow(kind, next, game, launchId);
      if (existing) {
        const temp = document.createElement('div');
        temp.innerHTML = html;
        const replacement = temp.firstElementChild;
        if (replacement) existing.replaceWith(replacement);
      } else if (html) {
        host.insertAdjacentHTML('beforeend', html);
      }
      _bindOutcomeHistoryButtons(game);
    };
    const tracker = hooks.trackSaveJob || _fallbackTrackSaveJob;
    try {
      const unsub = tracker(normalized.jobId, kind, { launchId, onUpdate });
      if (typeof unsub === 'function') _activeJobUnsubs.push(unsub);
    } catch { /* fallback safe */ }
  };
  attach('vault', payload.vault);
  attach('zip_backup', payload.zip_backup);
}

function _bindOutcomeHistoryButtons(game) {
  const card = $('recapCard');
  if (!card || !game) return;
  card.querySelectorAll('[data-recap-save-history]').forEach(btn => {
    btn.onclick = () => {
      const snapshotId = btn.dataset.recapSaveHistory || '';
      const launchId = btn.dataset.recapLaunch || '';
      openSaveHistory(game.id, { gameId: game.game_id, snapshotId, launchId, tab: 'vault' });
    };
  });
}

function _renderStats(payload) {
  const stats = [
    _stat(t('recap.duration'), duration(payload.seconds)),
    _stat(t('recap.started'), String(payload.started_at || '').replace('T', ' ') || '—'),
    _stat(t('recap.exit_code'), payload.exit_code === 0 ? t('recap.exit_clean') : String(payload.exit_code)),
    _stat(t('recap.screenshots'), String(payload.screenshots_taken ?? 0)),
  ];
  const ra = payload.ra || {};
  if (ra.tracked && ra.available) {
    const delta = ra.earned_delta ? ` (+${ra.earned_delta})` : '';
    stats.push(_stat(t('recap.achievements'), `${ra.earned}/${ra.total}${delta}${ra.mastered ? ' · ' + t('recap.mastered') : ''}`));
  }
  return `<div class="recap-stats">${stats.join('')}</div>`;
}

function _renderProgressActions(game) {
  if (!game) return '';
  const buttons = PROGRESS_ACTIONS.map(action =>
    `<button type="button" class="icon-button recap-progress${game.progress === action.value ? ' active' : ''}" data-recap-progress="${_esc(action.value)}">${_esc(t(action.label))}</button>`,
  ).join('');
  return `<div class="recap-section"><small class="recap-label">${_esc(t('recap.set_progress'))}</small><div class="recap-actions">${buttons}</div></div>`;
}

function _renderBookmarkSection(payload, game, checkpointForLaunch) {
  if (!game || !game.game_id || isRestrictedContext()) return '';
  const supportsPins = Boolean(AppState.continueShelf && Array.isArray(AppState.continueShelf.pins));
  return `<div class="recap-section recap-bookmark-section" id="recapBookmarkSection">
    <small class="recap-label">${_esc(t('recap.leave_bookmark'))}</small>
    <label class="field wide">
      <span class="visually-hidden">${_esc(t('recap.leave_bookmark'))}</span>
      <textarea id="recapBookmarkNote" rows="2" maxlength="2000" placeholder="${_esc(t('recap.bookmark_placeholder'))}"></textarea>
    </label>
    <small class="description" id="recapBookmarkHint">${_esc(t('recap.bookmark_pc_hint'))}</small>
    <div class="recap-bookmark-checks">
      <label class="check" id="recapKeepCheckpointWrap" ${checkpointForLaunch ? '' : 'hidden'}>
        <input type="checkbox" id="recapKeepCheckpoint">
        <span>${_esc(t('recap.keep_checkpoint'))}</span>
      </label>
      ${supportsPins ? `<label class="check"><input type="checkbox" id="recapPinContinue" checked> <span>${_esc(t('recap.pin_to_continue'))}</span></label>` : ''}
    </div>
    <div class="recap-actions">
      <button type="button" class="primary" id="recapSaveBookmark">${_esc(t('recap.save_bookmark'))}</button>
      <button type="button" class="icon-button" id="recapCopyNote" hidden>${_esc(t('recap.copy_note'))}</button>
    </div>
    <p class="description" id="recapBookmarkStatus" role="status" aria-live="polite"></p>
    <div class="recap-actions" id="recapBookmarkRecovery"></div>
  </div>`;
}

function _renderCaptureActions(payload, hooks) {
  const buttons = [];
  if (hooks.moment || payload?.capture?.moment) {
    buttons.push(`<button type="button" class="icon-button" data-recap-capture="moment" ${hooks.moment ? '' : 'disabled'}>${_esc(t('recap.moment'))}</button>`);
  }
  if (hooks.clip || payload?.capture?.clip) {
    buttons.push(`<button type="button" class="icon-button" data-recap-capture="clip" ${hooks.clip ? '' : 'disabled'}>${_esc(t('recap.clip'))}</button>`);
  }
  if (!buttons.length) return '';
  return `<div class="recap-section"><div class="recap-actions">${buttons.join('')}</div></div>`;
}

function _wireBookmarkForm(payload, game, initialCheckpoint) {
  if (!game || !game.game_id) return;
  const noteEl = $('recapBookmarkNote');
  const keepWrap = $('recapKeepCheckpointWrap');
  const keepCheck = $('recapKeepCheckpoint');
  const pinCheck = $('recapPinContinue');
  const saveBtn = $('recapSaveBookmark');
  const copyBtn = $('recapCopyNote');
  const statusEl = $('recapBookmarkStatus');
  const recoveryEl = $('recapBookmarkRecovery');
  if (!noteEl || !saveBtn) return;

  const launchId = String(payload.launch_id || '');
  let confirmedCheckpoint = initialCheckpoint;
  // Track saved moment_id so a retry-pin NEVER creates a second Moment!
  let savedMomentId = '';

  // If payload did not carry structured checkpoint metadata, probe resume status
  // once to see if a capture exists for THIS exact game + launch_id.
  if (!confirmedCheckpoint && launchId && !isRestrictedContext()) {
    const controller = new AbortController();
    _recapProbeController = controller;
    api(`/api/v2/resume/status?game_id=${encodeURIComponent(game.game_id)}`, { signal: controller.signal })
      .then(status => {
        if (controller.signal.aborted || _activeRecapLaunchId !== launchId) return;
        const matched = recapCheckpointForLaunch(payload, status);
        if (matched) {
          confirmedCheckpoint = matched;
          if (keepWrap) keepWrap.hidden = false;
        }
      })
      .catch(() => { /* optional probe */ });
  }

  const showCopyButton = () => {
    if (!copyBtn) return;
    copyBtn.hidden = !noteEl.value.trim();
  };
  noteEl.addEventListener('input', showCopyButton);
  if (copyBtn) {
    copyBtn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(noteEl.value);
        notify(t('recap.note_copied'));
      } catch {
        noteEl.select();
        notify(t('recap.note_copied'));
      }
    };
  }

  const attemptPin = async momentId => {
    if (!recoveryEl || !statusEl) return;
    recoveryEl.innerHTML = '';
    const pinResult = await pinGameToContinue({ gameId: game.game_id, momentId, silent: true });
    if (pinResult.ok) {
      statusEl.textContent = t('recap.bookmark_pinned');
      notify(t('recap.bookmark_pinned'));
      return true;
    }
    statusEl.textContent = t('recap.bookmark_pin_failed');
    recoveryEl.innerHTML = `<button type="button" class="icon-button" id="recapRetryPin">${_esc(t('recap.retry_pin'))}</button>`;
    const retryBtn = $('recapRetryPin');
    if (retryBtn) retryBtn.onclick = () => attemptPin(momentId);
    return false;
  };

  const submitBookmark = async ({ forceNoteOnly = false } = {}) => {
    if (!statusEl || !recoveryEl) return;
    recoveryEl.innerHTML = '';
    const wantsPin = Boolean(pinCheck?.checked && AppState.continueShelf);
    // If the Moment was already saved on an earlier attempt, NEVER create a duplicate!
    if (savedMomentId) {
      if (wantsPin) await attemptPin(savedMomentId);
      return;
    }
    const wantsCheckpoint = !forceNoteOnly && Boolean(keepCheck?.checked && confirmedCheckpoint);
    const body = {
      game_id: game.game_id,
      trigger: 'recap',
      launch_id: launchId,
      note: noteEl.value.trim(),
      capture: false,
      resume_state: wantsCheckpoint
        ? {
          capture_id: confirmedCheckpoint.captureId,
          launch_id: confirmedCheckpoint.launchId,
          strict: true,
        }
        : false,
    };
    if (wantsCheckpoint) body.require_checkpoint = true;

    saveBtn.disabled = true;
    try {
      const result = await api('/api/v2/moments', { method: 'POST', body: JSON.stringify(body) });
      const item = result.item || result;
      savedMomentId = String(item.moment_id || '');
      document.dispatchEvent(new CustomEvent('moments:created', { detail: { item, game } }));
      if (wantsPin && savedMomentId) {
        await attemptPin(savedMomentId);
      } else {
        statusEl.textContent = t('recap.bookmark_saved');
        notify(t('recap.bookmark_saved'));
      }
    } catch (error) {
      // Keep typed note intact for retry or copying!
      showCopyButton();
      if (error?.code === 'CHECKPOINT_UNAVAILABLE') {
        statusEl.textContent = t('recap.checkpoint_unavailable');
        recoveryEl.innerHTML = `<button type="button" class="icon-button" id="recapSaveNoteAlone">${_esc(t('recap.save_note_alone'))}</button>`;
        const aloneBtn = $('recapSaveNoteAlone');
        if (aloneBtn) aloneBtn.onclick = () => submitBookmark({ forceNoteOnly: true });
      } else {
        statusEl.textContent = error?.message || t('recap.bookmark_failed');
      }
    } finally {
      saveBtn.disabled = false;
    }
  };

  saveBtn.onclick = () => submitBookmark({ forceNoteOnly: false });
}

function _bindActions(payload, game, hooks, initialCheckpoint) {
  const card = $('recapCard');
  if (!card) return;
  card.querySelectorAll('[data-recap-progress]').forEach(button => {
    button.onclick = () => {
      const current = _findGame(payload);
      if (!current) return;
      updateGameStatus(current.id, button.dataset.recapProgress);
    };
  });
  card.querySelectorAll('[data-recap-capture]').forEach(button => {
    button.onclick = () => {
      const kind = button.dataset.recapCapture;
      const hook = hooks[kind];
      if (hook) {
        try {
          hook({ gameId: payload.game_id, launchId: payload.launch_id, game: _findGame(payload) });
        } catch { notify(t('recap.capture_failed')); }
      }
    };
  });
  _bindOutcomeHistoryButtons(game);
  _wireBookmarkForm(payload, game, initialCheckpoint);
}

async function showSessionRecap(payload, { force = false } = {}) {
  if (!payload || typeof payload !== 'object' || !recapEnabled() || isRestrictedContext()) return;
  const launchId = String(payload.launch_id || '');
  // FE-108: this dedupe exists for the *automatic* shows (the SSE recap and the
  // stopped-event fallback both fire for one launch). A user who clicks "Recap"
  // after the auto-show asked for it again, and got nothing at all.
  if (!force && launchId && launchId === _lastShownLaunchId) return;
  if (launchId) _lastShownLaunchId = launchId;
  const card = $('recapCard');
  const dialog = $('recapDialog');
  if (!card || !dialog) return;
  _cleanupRecapListeners();
  _activeRecapLaunchId = launchId;

  const hooks = await _captureSupport();
  const game = _findGame(payload);
  const initialCheckpoint = recapCheckpointForLaunch(payload, null);
  const name = _esc(payload.name || '—');
  const badges = [
    payload.partial ? `<span class="recap-badge">${_esc(t('recap.partial'))}</span>` : '',
    payload.game_missing ? `<span class="recap-badge">${_esc(t('recap.missing_game'))}</span>` : '',
  ].filter(Boolean).join('');
  card.innerHTML = `<div class="recap-head"><strong class="recap-game">${name}</strong>${badges}</div>`
    + _renderOutcomes(payload, game)
    + _renderStats(payload)
    + _renderBookmarkSection(payload, game, initialCheckpoint)
    + _renderProgressActions(game)
    + _renderCaptureActions(payload, hooks);
  _bindActions(payload, game, hooks, initialCheckpoint);
  _startOutcomeTrackers(payload, game, hooks);

  const dismiss = () => {
    _cleanupRecapListeners();
    _activeRecapLaunchId = '';
    consumeGamepadButtons();
    closeDialog(dialog);
  };
  const close = $('closeRecap');
  if (close) close.onclick = dismiss;
  const done = $('recapDone');
  if (done) done.onclick = dismiss;
  dialog.addEventListener('close', () => {
    _cleanupRecapListeners();
    _activeRecapLaunchId = '';
  }, { once: true });
  if (!dialog.open) {
    consumeGamepadButtons();
    openDialog(dialog);
  }
}

async function showSessionRecapForStopped(launchId = '') {
  // Polling path: the stopped event fired but the recap SSE may have dropped —
  // the route always serves the newest committed recap.
  if (!recapEnabled()) return;
  try {
    const payload = await api('/api/v2/sessions/recap');
    if (!payload || typeof payload !== 'object') return;
    // FE-108: the caller knows which launch just ended (sessions.js passes it),
    // and the parameter was dropped. Without it a recap stored by a previous run
    // was shown as though it were this one, and the dedupe key stayed empty.
    if (launchId && !payload.launch_id) payload.launch_id = String(launchId);
    await showSessionRecap(payload);
  } catch { /* no recap stored — nothing to show */ }
}

async function openSessionRecap() {
  try {
    const payload = await api('/api/v2/sessions/recap');
    await showSessionRecap(payload, { force: true });
  } catch { notify(t('recap.none')); }
}

export { showSessionRecap, showSessionRecapForStopped, openSessionRecap };
