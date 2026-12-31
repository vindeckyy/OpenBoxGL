/* Save Vault UI panel inside the Save History dialog and game detail saves card (ADR 0109). */
import { escapeHtml } from './util.js';
import { AppState, api, fetchJobById, gameIdOf, notify, waitForJob } from './state.js';
import { onOpen, subscribe } from './events.js';
import { t } from './i18n.js';
import { confirmAction } from './dialogs.js';

const JOB_EVENTS = ['job.progress', 'job.cancelling', 'job.finished', 'job.interrupted'];

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function resolveVaultTarget(gameOrId) {
  if (gameOrId && typeof gameOrId === 'object') {
    const gid = String(gameOrId.game_id || gameOrId.gameId || '').trim();
    const matched = gid
      ? AppState.games.find(item => String(item.game_id || '') === gid)
      : AppState.games.find(item => item.id === gameOrId.id);
    return {
      id: matched ? matched.id : gameOrId.id,
      gameId: gid || String(matched?.game_id || ''),
    };
  }
  const raw = String(gameOrId ?? '').trim();
  if (raw) {
    const byStable = AppState.games.find(item => String(item.game_id || '') === raw);
    if (byStable) return { id: byStable.id, gameId: String(byStable.game_id) };
  }
  const byRow = AppState.games.find(item => item.id === gameOrId || String(item.id) === raw);
  if (byRow) return { id: byRow.id, gameId: String(byRow.game_id || '') };
  const resolvedGid = gameIdOf(gameOrId);
  if (resolvedGid) return { id: gameOrId, gameId: resolvedGid };
  const looksNumeric = /^\d+$/.test(raw);
  return { id: looksNumeric ? Number(raw) : undefined, gameId: looksNumeric ? '' : raw };
}

function buildGameQuery(target) {
  if (target.gameId) return `game_id=${encodeURIComponent(target.gameId)}`;
  return `id=${encodeURIComponent(target.id ?? '')}`;
}

function buildGameBody(target) {
  const body = {};
  if (target.id !== undefined && target.id !== null) body.id = target.id;
  if (target.gameId) body.game_id = target.gameId;
  return body;
}

/**
 * Strictly match a Moment/session to a Vault snapshot by BOTH stable game_id and launch_id.
 * Manual, auto, pre-restore, pruned, or older snapshots without that link never match.
 */
function matchVaultSnapshotForMoment(snapshots, gameId, launchId) {
  const gid = String(gameId || '').trim();
  const lid = String(launchId || '').trim();
  if (!gid || !lid || !Array.isArray(snapshots)) return null;
  return snapshots.find(snap =>
    snap && typeof snap === 'object'
    && String(snap.game_id || '').trim() === gid
    && String(snap.launch_id || '').trim() === lid
  ) || null;
}

function extractErrorMessage(job, fallback) {
  if (!job || typeof job !== 'object') return fallback;
  if (job.error && typeof job.error === 'object' && job.error.message) return String(job.error.message);
  if (typeof job.error === 'string' && job.error.trim()) return job.error.trim();
  const res = job.result && typeof job.result === 'object' ? job.result : null;
  if (res?.reason) return String(res.reason);
  if (typeof job.message === 'string' && job.message.trim()) return job.message.trim();
  return fallback;
}

/**
 * Classify a restore job's terminal outcome truthfully.
 * Never reports success for partial, error, cancelled, interrupted, missing,
 * or truncated-without-counts results.
 */
function classifyRestoreOutcome(job) {
  if (!job || typeof job !== 'object' || job.missing || job.state === 'missing') {
    return {
      ok: false,
      severity: 'error',
      status: 'unknown',
      counts: null,
      safetySnapshotId: null,
      failureSample: [],
      message: 'Restore result could not be verified. Check Activity and Save History.',
    };
  }
  const state = String(job.state || '');
  const result = job.result && typeof job.result === 'object' ? job.result : job;
  const rawCounts = result.counts && typeof result.counts === 'object' ? result.counts : null;
  const counts = rawCounts && Object.keys(rawCounts).length > 0 ? rawCounts : null;
  const truncated = Boolean(result.truncated || result.result_truncated || job.truncated || job.result_truncated);
  const safetySnapshotId = result.safety_snapshot_id ? String(result.safety_snapshot_id) : null;
  const failureSample = Array.isArray(result.failure_sample)
    ? result.failure_sample
    : Array.isArray(result.files)
      ? result.files.filter(item => item && item.status === 'error').slice(0, 25)
      : [];

  if (state === 'cancelled' || result.cancelled) {
    return {
      ok: false,
      severity: 'warning',
      status: 'cancelled',
      counts,
      safetySnapshotId,
      failureSample,
      message: safetySnapshotId
        ? `Restore was cancelled. Safety snapshot ${safetySnapshotId} was preserved.`
        : 'Restore was cancelled.',
    };
  }
  if (state === 'interrupted') {
    return {
      ok: false,
      severity: 'error',
      status: 'failed',
      counts,
      safetySnapshotId,
      failureSample,
      message: extractErrorMessage(job, 'Restore was interrupted before completion.'),
    };
  }
  if (state === 'error') {
    return {
      ok: false,
      severity: 'error',
      status: 'failed',
      counts,
      safetySnapshotId,
      failureSample,
      message: extractErrorMessage(job, 'Restore failed.'),
    };
  }
  if (truncated && !counts) {
    return {
      ok: false,
      severity: 'warning',
      status: 'unknown',
      counts: null,
      safetySnapshotId,
      failureSample,
      message: 'Restore result exceeded the size limit without file counts. Verify your saves in Save History.',
    };
  }
  if (!counts) {
    return {
      ok: false,
      severity: 'warning',
      status: 'unknown',
      counts: null,
      safetySnapshotId,
      failureSample,
      message: 'Restore finished without verifiable file counts. Check Activity and Save History.',
    };
  }

  const errorCount = Number(counts.error || 0);
  const restoredCount = Number(counts.restored || 0);
  const removedCount = Number(counts.removed || 0);
  const precheckFailed = Boolean(result.precheck_failed);
  if (state === 'partial' || errorCount > 0 || result.partial_failure || precheckFailed) {
    const sampleNames = failureSample
      .map(item => (typeof item === 'string' ? item : (item?.relpath || item?.path || '')))
      .filter(Boolean)
      .slice(0, 3);
    const sampleSuffix = sampleNames.length ? ` Failed: ${sampleNames.join(', ')}.` : '';
    const safetySuffix = safetySnapshotId ? ` Safety snapshot ${safetySnapshotId} retained.` : '';
    const message = precheckFailed
      ? `Snapshot verification failed (${errorCount} file(s)); live saves were not modified.${sampleSuffix}`
      : `Partial restore: ${restoredCount} restored${removedCount ? `, ${removedCount} removed` : ''}, ${errorCount} failed.${sampleSuffix}${safetySuffix}`;
    return {
      ok: false,
      severity: precheckFailed ? 'error' : 'warning',
      status: precheckFailed ? 'failed' : 'partial',
      counts,
      safetySnapshotId,
      failureSample,
      message,
    };
  }

  if (state !== 'done') {
    return {
      ok: false,
      severity: 'warning',
      status: 'unknown',
      counts,
      safetySnapshotId,
      failureSample,
      message: `Restore ended in unexpected state (${state || 'unknown'}).`,
    };
  }

  return {
    ok: true,
    severity: 'success',
    status: 'saved',
    counts,
    safetySnapshotId,
    failureSample: [],
    message: t('vault.restored'),
  };
}

/**
 * Convert an authoritative OperationService job snapshot into the C2 recap outcome shape
 * for either 'vault' or 'zip_backup'. Never infers success from queued/running/missing jobs.
 */
function resolveSaveJobOutcome(job, kind = 'vault') {
  const isZip = kind === 'zip_backup';
  const base = (status, extra = {}) => {
    const out = {
      status,
      job_id: job?.job_id || null,
      snapshot_id: null,
      reason: '',
      captured_at: null,
      from_this_launch: true,
      ...extra,
    };
    if (isZip) {
      out.snapshot_id = null;
      if (!('backup' in out)) out.backup = null;
    }
    return out;
  };
  if (!job || typeof job !== 'object' || job.missing || job.state === 'missing') {
    return base('unknown', { reason: 'Backup job status could not be confirmed.', from_this_launch: false });
  }
  const state = String(job.state || '');
  if (state === 'queued' || state === 'running' || state === 'cancelling') {
    return base('running', { reason: job.message || 'Backing up saves' });
  }
  const result = job.result && typeof job.result === 'object' ? job.result : job;
  if (state === 'cancelled' || result.cancelled) {
    return base('cancelled', { reason: extractErrorMessage(job, 'Backup was cancelled.') });
  }
  if (state === 'interrupted') {
    return base('failed', { reason: extractErrorMessage(job, 'Backup was interrupted before completion.') });
  }
  if (state === 'error') {
    return base('failed', { reason: extractErrorMessage(job, 'Backup failed.') });
  }
  if (result.no_saves === true) {
    return base('no_saves', { reason: String(result.reason || 'No eligible saves found.') });
  }
  if (result.skipped === true) {
    return base('skipped', { reason: String(result.reason || 'Automatic backup was skipped.'), from_this_launch: false });
  }
  const rawCounts = result.counts && typeof result.counts === 'object' ? result.counts : null;
  const counts = rawCounts && Object.keys(rawCounts).length > 0 ? rawCounts : null;
  if (state === 'partial' || (counts && Number(counts.error || 0) > 0)) {
    return base('partial', {
      snapshot_id: isZip ? null : (result.snapshot_id || null),
      backup: isZip ? (result.backup || null) : undefined,
      captured_at: result.created_at || job.finished_at || null,
      reason: extractErrorMessage(job, 'Backup completed with file errors.'),
    });
  }
  if (state === 'done') {
    if (isZip) {
      const backupName = result.backup ? String(result.backup) : null;
      if (backupName) {
        return base('saved', {
          backup: backupName,
          captured_at: result.created_at || job.finished_at || null,
        });
      }
      return base('unknown', { reason: 'Backup finished without an archive name.' });
    }
    const snapId = result.snapshot_id ? String(result.snapshot_id) : null;
    if (snapId) {
      return base('saved', {
        snapshot_id: snapId,
        captured_at: result.created_at || job.finished_at || null,
      });
    }
    return base('unknown', { reason: 'Snapshot finished without a verified snapshot ID.' });
  }
  return base('unknown', { reason: '' });
}

/**
 * Watch a running on-close Vault or ZIP job via Activity SSE + authoritative `/api/v2/jobs`
 * lookup and call `onUpdate(outcome, job)` ONLY for this job. Returns an unsubscribe function
 * so dismissing the recap stops updates while leaving the job in Activity.
 */
function trackRecapSaveJob(jobId, kind, { launchId = '', onUpdate = null } = {}) {
  if (!jobId || typeof onUpdate !== 'function') return () => {};
  let disposed = false;
  let terminal = false;
  let timer = 0;

  const emitOutcome = job => {
    if (disposed || terminal) return;
    const outcome = resolveSaveJobOutcome(job, kind);
    const isFinal = !['running'].includes(outcome.status);
    if (isFinal) {
      terminal = true;
      cleanup();
    }
    try { onUpdate(outcome, job, { launchId, jobId, kind }); } catch { /* caller guard */ }
  };

  const pollNow = async () => {
    if (disposed || terminal) return;
    try {
      const job = await fetchJobById(jobId);
      if (disposed || terminal) return;
      if (job) {
        emitOutcome(job);
      }
    } catch { /* transient poll failure — wait for SSE or next check */ }
  };

  const unsubEvents = subscribe(JOB_EVENTS, event => {
    if (disposed || terminal) return;
    let payload;
    try { payload = JSON.parse(event.data); } catch { return; }
    if (!payload || payload.job_id !== jobId) return;
    if (event.type === 'job.finished' || event.type === 'job.interrupted') {
      pollNow();
    } else {
      emitOutcome(payload);
    }
  });
  const unsubOpen = onOpen(() => {
    if (!disposed && !terminal) pollNow();
  });

  function cleanup() {
    disposed = true;
    clearInterval(timer);
    timer = 0;
    if (typeof unsubEvents === 'function') unsubEvents();
    if (typeof unsubOpen === 'function') unsubOpen();
  }

  pollNow();
  timer = setInterval(pollNow, 1500);
  return cleanup;
}

async function fetchVaultForGame(gameOrId) {
  const target = resolveVaultTarget(gameOrId);
  return api(`/api/v2/saves/vault?${buildGameQuery(target)}`);
}

async function renderVaultSummaryBadge(slot, gameOrId) {
  if (!slot) return;
  try {
    const target = resolveVaultTarget(gameOrId);
    const status = await api(`/api/v2/saves/vault/status?${buildGameQuery(target)}`);
    if (status.enabled === false) {
      slot.textContent = '';
      return;
    }
    const count = Number(status.game_snapshots || 0);
    const bytes = Number(status.game_bytes || 0);
    slot.textContent = count
      ? t(count === 1 ? 'vault.summary_count_one' : 'vault.summary_count', { count, size: formatBytes(bytes) })
      : t('vault.summary_empty');
  } catch {
    slot.textContent = '';
  }
}

async function renderSaveVaultPanel(
  container,
  gameOrId,
  { onChanged = null, highlightSnapshotId = '', launchId = '' } = {},
) {
  if (!container) return;
  const target = resolveVaultTarget(gameOrId);
  const query = buildGameQuery(target);
  const bodyBase = buildGameBody(target);
  container.innerHTML = `<p class="description">${escapeHtml(t('common.loading'))}</p>`;
  let payload;
  try {
    payload = await fetchVaultForGame(target);
  } catch (error) {
    container.innerHTML = `<p class="description">${escapeHtml(error.message || String(error))}</p>`;
    return;
  }
  if (payload.enabled === false) {
    container.innerHTML = `<p class="description">${escapeHtml(t('vault.disabled'))}</p>`;
    return;
  }
  const snapshots = Array.isArray(payload.snapshots) ? payload.snapshots : [];
  const status = payload.status || {};
  const wantedSnapId = String(highlightSnapshotId || '').trim();
  const matchedByLaunch = !wantedSnapId && launchId
    ? matchVaultSnapshotForMoment(snapshots, target.gameId, launchId)
    : null;
  const targetSnapId = wantedSnapId || String(matchedByLaunch?.id || '');
  const hasHighlighted = Boolean(targetSnapId && snapshots.some(snap => snap.id === targetSnapId));
  const missingHighlightNotice = wantedSnapId && !hasHighlighted
    ? '<p class="description" role="status">The linked snapshot is no longer in Save History (it may have been pruned or deleted).</p>'
    : '';
  const warn = status.over_5gb_warning
    ? `<p class="description"><strong>${escapeHtml(t('vault.disk_warning', { size: formatBytes(status.bytes) }))}</strong></p>`
    : '';
  const rowsHtml = snapshots.length
    ? snapshots.map(snap => {
      const when = escapeHtml(String(snap.created_at || '').replace('T', ' ').replace('Z', ' UTC'));
      const trig = escapeHtml(snap.trigger || 'manual');
      const isTarget = Boolean(targetSnapId && snap.id === targetSnapId);
      return `<div class="backlog-row${isTarget ? ' active' : ''}" data-vault-row="${escapeHtml(snap.id)}"${isTarget ? ' aria-current="true"' : ''}>
        <div class="grow">
          <strong>${when}</strong> · <span class="badge">${trig}</span>
          <small class="description">${escapeHtml(t('vault.row_meta', { files: snap.files || 0, size: formatBytes(snap.bytes) }))}</small>
        </div>
        <button type="button" class="icon-button" data-vault-diff="${escapeHtml(snap.id)}">${escapeHtml(t('vault.diff'))}</button>
        <button type="button" class="icon-button" data-vault-restore="${escapeHtml(snap.id)}">${escapeHtml(t('vault.restore'))}</button>
        <button type="button" class="icon-button" data-vault-delete="${escapeHtml(snap.id)}">${escapeHtml(t('vault.delete'))}</button>
      </div>`;
    }).join('')
    : `<p class="description">${escapeHtml(t('vault.empty'))}</p>`;

  container.innerHTML = `
    <div class="extras">
      <button type="button" class="primary" id="vaultSnapshotNow">${escapeHtml(t('vault.snapshot_now'))}</button>
      <span class="description">${escapeHtml(t((status.snapshots || 0) === 1 ? 'vault.total_usage_one' : 'vault.total_usage', { count: status.snapshots || 0, size: formatBytes(status.bytes || 0) }))}</span>
    </div>
    ${warn}
    ${missingHighlightNotice}
    <div id="vaultActionStatus" class="description" role="status" aria-live="polite"></div>
    <div class="history-list" id="vaultSnapshotList">${rowsHtml}</div>
    <div id="vaultDiffPreview" class="detail-card" hidden></div>
  `;

  if (hasHighlighted) {
    const targetRow = container.querySelector(`[data-vault-row="${CSS.escape(targetSnapId)}"]`);
    if (targetRow && typeof targetRow.scrollIntoView === 'function') {
      targetRow.scrollIntoView({ block: 'nearest' });
    }
  }

  const reload = async () => {
    await renderSaveVaultPanel(container, target, { onChanged, highlightSnapshotId: targetSnapId, launchId });
    if (onChanged) onChanged();
  };

  container.querySelector('#vaultSnapshotNow')?.addEventListener('click', async () => {
    const statusEl = container.querySelector('#vaultActionStatus');
    try {
      const queued = await api('/api/v2/saves/vault/snapshot', {
        method: 'POST',
        body: JSON.stringify({ ...bodyBase, trigger: 'manual' }),
      });
      if (statusEl) statusEl.textContent = t('vault.snapshotting');
      const job = await waitForJob(queued.job_id);
      const outcome = resolveSaveJobOutcome(job, 'vault');
      if (outcome.status === 'saved') {
        notify('success', t('vault.snapshot_created'));
        await reload();
        return;
      }
      const message = outcome.reason || 'Snapshot did not complete.';
      if (statusEl) statusEl.textContent = message;
      notify(outcome.status === 'cancelled' || outcome.status === 'no_saves' ? 'warning' : 'error', message);
    } catch (error) {
      if (statusEl) statusEl.textContent = error.message || String(error);
      notify('error', error.message || String(error));
    }
  });

  container.querySelectorAll('[data-vault-diff]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const snapId = btn.dataset.vaultDiff;
      const box = container.querySelector('#vaultDiffPreview');
      if (!box) return;
      box.hidden = false;
      box.innerHTML = `<p class="description">${escapeHtml(t('common.loading'))}</p>`;
      try {
        const diff = await api(`/api/v2/saves/vault/diff?${query}&snapshot_id=${encodeURIComponent(snapId)}`);
        const c = diff.counts || {};
        const changed = (diff.changed || []).slice(0, 8).map(item => `<li><code>${escapeHtml(item.relpath || item.path)}</code></li>`).join('');
        box.innerHTML = `
          <h4>${escapeHtml(t('vault.diff_title'))}</h4>
          <p class="description">${escapeHtml(t('vault.diff_counts', { added: c.added || 0, changed: c.changed || 0, removed: c.removed || 0, unchanged: c.unchanged || 0 }))}</p>
          ${changed ? `<ul>${changed}</ul>` : ''}
        `;
      } catch (error) {
        box.innerHTML = `<p class="description">${escapeHtml(error.message || String(error))}</p>`;
      }
    });
  });

  container.querySelectorAll('[data-vault-restore]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const snapId = btn.dataset.vaultRestore;
      const statusEl = container.querySelector('#vaultActionStatus');
      try {
        // Dry run is read-only and returns the exact preview_digest checked before writing.
        const dry = await api('/api/v2/saves/vault/restore', {
          method: 'POST',
          body: JSON.stringify({ ...bodyBase, snapshot_id: snapId, dry_run: true }),
        });
        const c = dry.diff?.counts || {};
        const ok = await confirmAction({
          title: t('vault.restore_title'),
          message: t('vault.restore_message', { added: c.added || 0, changed: c.changed || 0 }),
          consequence: t('vault.restore_consequence'),
          confirmLabel: t('vault.restore'),
        });
        if (!ok) return;
        // UI restore NEVER sends skip_safety, never removes extra files implicitly, and never auto-launches.
        const restoreReq = {
          ...bodyBase,
          snapshot_id: snapId,
          dry_run: false,
          include_removals: false,
        };
        if (dry.preview_digest) restoreReq.expected_preview_digest = dry.preview_digest;
        const queued = await api('/api/v2/saves/vault/restore', {
          method: 'POST',
          body: JSON.stringify(restoreReq),
        });
        if (statusEl) statusEl.textContent = t('vault.restoring');
        const job = await waitForJob(queued.job_id);
        const outcome = classifyRestoreOutcome(job);
        if (statusEl) statusEl.textContent = outcome.message;
        notify(outcome.severity, outcome.message);
        await reload();
      } catch (error) {
        const msg = error.code === 'PREVIEW_STALE'
          ? 'Live saves changed since preview. Review the diff again before restoring.'
          : (error.message || String(error));
        if (statusEl) statusEl.textContent = msg;
        notify('error', msg);
      }
    });
  });

  container.querySelectorAll('[data-vault-delete]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const snapId = btn.dataset.vaultDelete;
      const ok = await confirmAction({
        title: t('vault.delete_title'),
        message: t('vault.delete_message'),
        consequence: t('vault.delete_consequence'),
        confirmLabel: t('vault.delete'),
      });
      if (!ok) return;
      try {
        await api('/api/v2/saves/vault/delete', {
          method: 'POST',
          body: JSON.stringify({ ...bodyBase, snapshot_id: snapId }),
        });
        notify('info', t('vault.deleted'));
        await reload();
      } catch (error) {
        notify('error', error.message || String(error));
      }
    });
  });
}

export {
  classifyRestoreOutcome,
  matchVaultSnapshotForMoment,
  renderSaveVaultPanel,
  renderVaultSummaryBadge,
  resolveSaveJobOutcome,
  trackRecapSaveJob,
};
