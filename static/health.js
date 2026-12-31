import { subscribe } from './events.js';
/* Library health score UI (Flagship 8: H4 desktop dialog, H6 rescan toast).
 *
 * The score is measured by pkg/parity/parity_library_health.py and served
 * cached by /api/v2/library/health. This module renders the dashboard card
 * and the breakdown dialog, and runs the one-click fix queue with dry-run
 * previews. Fixes never run without explicit consent; every executed fix
 * records an undo token in the fix journal.
 */
import { $, escapeHtml } from './util.js';
import { AppState, api, notify, nativePickFolder, showToast } from './state.js';
import { isJobActive } from './machines.js';
import { t } from './i18n.js';
import { refresh, render, openRepairWizard } from './library.js';
import { confirmAction } from './dialogs.js';

const DIMENSIONS = ['file_integrity', 'duplicates', 'artwork', 'metadata', 'launch_readiness'];
const PAGE_SIZE = 25;
let _lastScore = null;
let _sseStarted = false;

export function dimensionLabel(dimension) {
  return t(`health.dim_${dimension}`, dimension);
}

export async function fetchHealthSnapshot() {
  const snapshot = await api('/api/v2/library/health');
  if (typeof snapshot?.score === 'number') _lastScore = snapshot.score;
  return snapshot;
}

function scoreClass(score) {
  return score >= 85 ? 'health-great' : score >= 60 ? 'health-ok' : 'health-poor';
}

function dimensionBar(dimension, info) {
  const sub = info?.score ?? 0;
  return `<div class="health-dim" data-health-dim="${dimension}">
    <button type="button" class="health-dim-head" data-health-toggle="${dimension}" aria-expanded="false">
      <span class="health-dim-name">${escapeHtml(dimensionLabel(dimension))}</span>
      <span class="health-bar"><span class="health-bar-fill ${scoreClass(sub)}" style="width:${sub}%"></span></span>
      <span class="health-dim-score">${sub}</span>
      <span class="health-dim-count">${info?.issues ?? 0} ${escapeHtml(t('health.issues'))}</span>
    </button>
    <div class="health-dim-body" data-health-body="${dimension}" hidden>
      <div class="health-issues" data-health-issues="${dimension}"></div>
      <div class="health-dim-actions">
        <button type="button" class="icon-button" data-health-more="${dimension}" hidden>${escapeHtml(t('health.load_more'))}</button>
        <button type="button" class="primary" data-health-fix="${dimension}">${escapeHtml(t('health.fix_all_dimension'))}</button>
      </div>
    </div>
  </div>`;
}

function issueRow(issue) {
  return `<button type="button" class="metadata-result icon-button" data-health-game="${issue.index ?? ''}" data-health-gid="${escapeHtml(issue.game_id || '')}">
    <div><strong>${escapeHtml(issue.name || t('health.unnamed'))}</strong><small>${escapeHtml(issue.source || 'Local')} · ${escapeHtml(issue.reason)} · ${escapeHtml(issue.detail || '')}</small></div>
  </button>`;
}

async function loadIssuePage(dimension, offset) {
  const source = $('healthSourceFilter')?.value || '';
  const query = new URLSearchParams({ dimension, limit: String(PAGE_SIZE), offset: String(offset) });
  if (source) query.set('source', source);
  const result = await api(`/api/v2/library/health/issues?${query.toString()}`);
  const host = document.querySelector(`[data-health-issues="${dimension}"]`);
  if (!host) return;
  if (offset === 0) host.innerHTML = '';
  host.insertAdjacentHTML('beforeend', (result.issues || []).map(issueRow).join(''));
  host.querySelectorAll('[data-health-game]').forEach(button => {
    button.onclick = () => {
      // FE-110: `data-health-game` is empty for an issue with no row index, and
      // `Number('') === 0` -- so clicking one selected the first game in the
      // library. Resolve the stable id first and treat an empty index as "none".
      const gid = String(button.dataset.healthGid || '');
      const fromStable = gid ? AppState.games.find(item => String(item.game_id || '') === gid) : null;
      const raw = button.dataset.healthGame;
      const index = raw === undefined || raw === '' ? NaN : Number(raw);
      if (fromStable) AppState.selectedId = fromStable.id;
      else if (Number.isInteger(index) && index >= 0 && index < AppState.games.length) AppState.selectedId = index;
      $('healthScoreDialog')?.close();
      render();
    };
  });
  const more = document.querySelector(`[data-health-more="${dimension}"]`);
  if (more) {
    const next = offset + PAGE_SIZE;
    more.hidden = next >= (result.total || 0);
    more.onclick = () => loadIssuePage(dimension, next);
  }
}

function bindDialog(snapshot) {
  const dialog = $('healthScoreDialog');
  dialog.querySelectorAll('[data-health-toggle]').forEach(button => {
    button.onclick = async () => {
      const dimension = button.dataset.healthToggle;
      const body = dialog.querySelector(`[data-health-body="${dimension}"]`);
      const open = body.hidden;
      body.hidden = !open;
      button.setAttribute('aria-expanded', String(open));
      if (open && !body.dataset.loaded) {
        body.dataset.loaded = '1';
        try { await loadIssuePage(dimension, 0); }
        catch (error) { notify(error.message); }
      }
    };
  });
  dialog.querySelectorAll('[data-health-fix]').forEach(button => {
    button.onclick = () => fixDimension(button.dataset.healthFix);
  });
  $('healthSourceFilter')?.addEventListener('change', () => {
    dialog.querySelectorAll('[data-health-body]').forEach(async body => {
      const dimension = body.dataset.healthBody;
      // FE-110: a collapsed dimension was skipped entirely and kept its
      // `loaded` flag, so expanding it later showed the previous source's
      // issues under the new filter. The filter invalidates every fetched page,
      // and only the visible bodies are refetched now.
      delete body.dataset.loaded;
      body.querySelector('[data-health-issues]')?.replaceChildren();
      const more = body.querySelector('[data-health-more]');
      if (more) more.hidden = true;
      if (body.hidden) return;
      body.dataset.loaded = '1';
      try { await loadIssuePage(dimension, 0); } catch (error) { notify(error.message); }
    });
  });
}

export async function openHealthScore() {
  const dialog = $('healthScoreDialog');
  if (!dialog) return;
  $('closeHealthScore').onclick = () => dialog.close();
  $('doneHealthScore').onclick = () => dialog.close();
  $('healthScoreBody').innerHTML = `<p class="description">${escapeHtml(t('common.loading'))}</p>`;
  if (!dialog.open) dialog.showModal();
  try {
    const snapshot = await fetchHealthSnapshot();
    if (!snapshot.scanned) {
      $('healthScoreBody').innerHTML = `
        <p class="description">${escapeHtml(t('health.no_scan'))}</p>
        <div class="dialog-actions"><button type="button" class="primary" id="healthRescan">${escapeHtml(t('health.rescan'))}</button></div>`;
      $('healthRescan').onclick = () => rescanLibrary();
      $('healthScoreBody').insertAdjacentHTML('beforeend', launchAuditSection());
      renderLaunchAudit();
      return;
    }
    const dims = snapshot.dimensions || {};
    const worst = DIMENSIONS.reduce((acc, dim) => (!acc || (dims[dim]?.score ?? 100) < (dims[acc]?.score ?? 100) ? dim : acc), null);
    $('healthScoreBody').innerHTML = `
      <div class="health-hero">
        <div class="health-score ${scoreClass(snapshot.score)}">${snapshot.score}</div>
        <div class="health-hero-meta">
          <div><strong>${escapeHtml(t('health.title'))}</strong></div>
          <div class="description">${escapeHtml(t('health.computed', { count: snapshot.game_count }))} · ${escapeHtml(String(snapshot.computed_at || '').replace('T', ' '))}</div>
          ${worst ? `<div class="description">${escapeHtml(t('health.weakest', { dimension: dimensionLabel(worst) }))}</div>` : ''}
        </div>
        <button type="button" class="icon-button" id="healthRescan">${escapeHtml(t('health.rescan'))}</button>
      </div>
      <div class="health-dims">${DIMENSIONS.map(dim => dimensionBar(dim, dims[dim])).join('')}</div>
      <div class="extras health-source-filter"><label class="field"><span>Source</span><select id="healthSourceFilter"><option value="">All sources</option>${(snapshot.sources || []).map(source => `<option>${escapeHtml(source)}</option>`).join('')}</select></label>${Object.entries(snapshot.source_counts || {}).map(([source, counts]) => `<span class="badge">${escapeHtml(source)} ${counts.issues}</span>`).join('')}</div>
      <p class="description"><button type="button" class="link-button" id="healthHowScored">${escapeHtml(t('health.how_scored'))}</button></p>
      ${launchAuditSection()}`;
    $('healthRescan').onclick = () => rescanLibrary();
    $('healthHowScored').onclick = () => notify(t('health.how_scored_detail'));
    bindDialog(snapshot);
    renderLaunchAudit();
  } catch (error) {
    $('healthScoreBody').innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
  }
}

/** Compact card rendered at the top of the audit dialog (settings.js region). */
export async function renderHealthScoreCard() {
  const host = $('healthSummary');
  if (!host || host.querySelector('[data-health-card]')) return;
  const card = document.createElement('div');
  card.className = 'health-card';
  card.dataset.healthCard = '1';
  card.innerHTML = `<span class="health-card-label">${escapeHtml(t('health.title'))}</span><span class="health-card-score">…</span><button type="button" class="icon-button">${escapeHtml(t('health.details'))}</button>`;
  card.querySelector('button').onclick = () => { $('healthDialog')?.close(); openHealthScore(); };
  host.prepend(card);
  try {
    const snapshot = await fetchHealthSnapshot();
    const score = card.querySelector('.health-card-score');
    if (snapshot.scanned) {
      score.textContent = snapshot.score;
      score.classList.add(scoreClass(snapshot.score));
    } else {
      score.textContent = '–';
    }
  } catch { /* card stays; the dialog button still opens the score view */ }
}

export async function rescanLibrary() {
  try {
    const queued = await api('/api/v2/library/health/scan', { method: 'POST', body: '{}' });
    notify(t('health.scan_queued'));
    return queued;
  } catch (error) { notify(error.message); return null; }
}

// ── Fix queue ────────────────────────────────────────────────────────────────

function showHealthUndoToast(message, fixId, undoKind) {
  // The toast manager owns the surface. Writing #toast.innerHTML here is what
  // destroyed a live Undo button when the SSE job.finished handler raced it.
  showToast({
    level: 'info',
    text: message,
    action: t('trash.undo'),
    ms: 8000,
    onAction: async () => {
      try {
        const result = await api('/api/v2/library/health/undo', { method: 'POST', body: JSON.stringify({ fix_id: fixId }) });
        // FE-110: both backends answer 200 with `{undone: false, detail}` when
        // there is no undo batch (an Artwork Doctor job, for one), so the old
        // unconditional toast claimed a revert that never happened.
        if (result?.undone === false) {
          notify('warning', result.detail || t('health.undo_unavailable'));
          return;
        }
        notify(t('health.undone'));
        await refresh();
        await openHealthScore();
      } catch (error) { notify(error.message); }
    },
  });
}

async function fixDimension(dimension) {
  let preview;
  try {
    let body = { dimension, issue_ids: 'all', dry_run: true };
    if (dimension === 'file_integrity') {
      const folder = await nativePickFolder().catch(() => null);
      if (!folder) { notify(t('health.need_folder')); return; }
      body.folder = folder;
    }
    preview = await api('/api/v2/library/health/fix', { method: 'POST', body: JSON.stringify(body) });
  } catch (error) { notify(error.message); return; }
  const plan = preview.plan || {};
  if (plan.action === 'open_editor' || plan.action === 'open_emulator_profiles') {
    notify(plan.detail || t('health.manual_fix'));
    return;
  }
  const target = plan.merges ? t('health.preview_merges', { count: plan.merges.length })
    : plan.targets ? t('health.preview_targets', { count: plan.targets.length })
    : plan.matches ? t('health.preview_matches', { count: plan.matches.length })
    : t('health.preview_unknown');
  const ok = await confirmAction({
    title: t('health.fix_title', { dimension: dimensionLabel(dimension) }),
    message: target,
    consequence: t('health.fix_consequence'),
    recovery: t('health.fix_recovery'),
    confirmLabel: t('health.fix_confirm'),
    destructive: dimension === 'duplicates',
  });
  if (!ok) return;
  try {
    const result = await api('/api/v2/library/health/fix', {
      method: 'POST',
      body: JSON.stringify({ dimension, issue_ids: 'all', dry_run: false, base_token: preview.base_token, folder: preview.plan?.folder }),
    });
    if (result.executed === false) { notify(result.detail || t('health.manual_fix')); return; }
    const summary = result.summary || {};
    const doneMsg = t('health.fix_done', { count: summary.merged ?? summary.updated ?? summary.games ?? 0 });
    if (result.undo?.fix_id) showHealthUndoToast(doneMsg, result.undo.fix_id, result.undo.kind);
    else notify(doneMsg);
    // FE-110: render() repainted from the pre-fix AppState, so the merged or
    // relinked records the fix wrote were invisible until the next refresh, and
    // the health dialog kept showing the issues that had just been fixed.
    await refresh();
    await openHealthScore();
  } catch (error) { notify(error.message); }
}

// ── F1: Launch Readiness ─────────────────────────────────────────────────────
// The Launch Doctor run across every game, grouped by root cause, served from
// the cached report at /api/v2/launch/audit. Reading never scans; the button
// queues a background job, and this panel polls while it runs.

const AUDIT_POLL_MS = 1500;
let _auditPoll = 0;

function launchAuditSection() {
  return `<section class="launch-audit" aria-labelledby="launchAuditTitle">
    <h3 id="launchAuditTitle">${escapeHtml(t('launch_audit.title'))}</h3>
    <p class="description">${escapeHtml(t('launch_audit.intro'))}</p>
    <div id="launchAuditBody"><p class="description">${escapeHtml(t('common.loading'))}</p></div>
  </section>`;
}

function auditGroupRow(group, gameCount) {
  const share = gameCount ? Math.max(1, Math.round((group.count / gameCount) * 100)) : 0;
  const tone = group.severity === 'error' ? 'health-poor' : group.severity === 'warning' ? 'health-ok' : 'health-great';
  const key = escapeHtml(group.key);
  const fix = group.fix_action || {};
  const app = fix.kind === 'flatpak_install' ? String(fix.payload?.app_id || '') : '';
  const count = Number(group.count) || 0;
  // A group shares one cause, so one grant or one install covers every game in it.
  const grant = fix.kind === 'flatpak_grant' ? fix.payload || {} : null;
  // A missing game file is fixed by relinking; the wizard is limited to this group's games.
  const relink = group.code === 'PATH_MISSING';
  return `<div class="health-dim" data-audit-group="${key}">
    <button type="button" class="health-dim-head" data-audit-toggle="${key}" aria-expanded="false">
      <span class="health-dim-name">${escapeHtml(group.subject ? `${group.code} · ${group.subject}` : group.code)}</span>
      <span class="health-bar"><span class="health-bar-fill ${tone}" style="width:${share}%"></span></span>
      <span class="health-dim-count">${escapeHtml(t('library.games_count', { count: group.count }))}</span>
    </button>
    <div class="health-dim-body" data-audit-body="${key}" hidden>
      <p class="description">${escapeHtml(group.message || '')}</p>
      <div class="health-issues" data-audit-members="${key}"></div>
      <div class="health-dim-actions">
        <button type="button" class="icon-button" data-audit-more="${key}" hidden>${escapeHtml(t('health.load_more'))}</button>
        ${app ? `<button type="button" class="primary" data-audit-install="${escapeHtml(app)}">${escapeHtml(t('launch_audit.install_group', { app, count }))}</button>` : ''}
        ${relink ? `<button type="button" class="primary" data-audit-relink="${key}">${escapeHtml(t('launch_audit.find_moved', { count }))}</button>` : ''}
        ${grant?.app_id && grant?.path ? `<button type="button" class="primary" data-audit-grant-app="${escapeHtml(grant.app_id)}" data-audit-grant-folder="${escapeHtml(grant.path)}" data-audit-grant-count="${count}" data-audit-grant-key="${key}">${escapeHtml(t('launch_audit.grant_group', { count }))}</button>` : ''}
      </div>
    </div>
  </div>`;
}

async function loadAuditMembers(key, offset) {
  const result = await api(`/api/v2/launch/audit?group=${encodeURIComponent(key)}&limit=${PAGE_SIZE}&offset=${offset}`);
  const host = [...document.querySelectorAll('[data-audit-members]')].find(node => node.dataset.auditMembers === key);
  if (!host) return;
  const members = result.members || { games: [], total: 0 };
  if (offset === 0) host.innerHTML = '';
  host.insertAdjacentHTML('beforeend', members.games.map(member => `<button type="button" class="metadata-result icon-button" data-audit-game="${escapeHtml(member.game_id)}">
    <div><strong>${escapeHtml(member.name || t('health.unnamed'))}</strong></div>
  </button>`).join(''));
  host.querySelectorAll('[data-audit-game]').forEach(button => {
    // "Show me": select the game, whose details pane runs the Doctor for it.
    button.onclick = () => {
      const game = AppState.games.find(item => String(item.game_id) === button.dataset.auditGame);
      if (!game) { notify(t('launch_audit.game_gone')); return; }
      AppState.selectedId = game.id;
      $('healthScoreDialog')?.close();
      render();
    };
  });
  const more = [...document.querySelectorAll('[data-audit-more]')].find(node => node.dataset.auditMore === key);
  if (more) {
    const next = offset + PAGE_SIZE;
    more.hidden = next >= members.total;
    more.onclick = () => loadAuditMembers(key, next).catch(error => notify(error.message));
  }
}

async function installForGroup(app) {
  const ok = await confirmAction({
    title: t('launch_audit.install_title'),
    message: t('launch_audit.install_message', { app }),
    confirmLabel: t('launch_audit.install', { app }),
  });
  if (!ok) return;
  try {
    await api('/api/emulators/install', { method: 'POST', body: JSON.stringify({ app_id: app }) });
    notify(t('launch_audit.install_started', { app }));
  } catch (error) { notify(error.message); }
}

async function grantForGroup(app, folder, count, key) {
  const ok = await confirmAction({
    title: t('library.grant.title'),
    message: folder,
    consequence: t('library.grant.consequence'),
    confirmLabel: t('library.grant.confirm'),
  });
  if (!ok) return;
  try {
    await api('/api/v2/launch/grant', { method: 'POST', body: JSON.stringify({ app_id: app, folder }) });
  } catch (error) { notify(error.message); return; }
  try {
    // Only this group's games are checked again; the grant covers all of them.
    await api('/api/v2/launch/audit/refresh', { method: 'POST', body: JSON.stringify({ group: key }) });
    notify(t('notify.launch_audit.grant_group_done', { count }));
  } catch (error) {
    // The grant is in place; only this list is out of date until a check runs.
    notify(t('notify.launch_audit.grant_recheck_needed'));
  }
  renderLaunchAudit();
}

async function runLaunchAudit() {
  try {
    await api('/api/v2/launch/audit/scan', { method: 'POST', body: JSON.stringify({ deep: Boolean($('launchAuditDeep')?.checked) }) });
    notify(t('launch_audit.queued'));
  } catch (error) { notify(error.message); return; }
  renderLaunchAudit();
}

export async function renderLaunchAudit() {
  const host = $('launchAuditBody');
  if (!host) return;
  clearTimeout(_auditPoll);
  let result;
  try {
    result = await api('/api/v2/launch/audit');
  } catch (error) {
    host.innerHTML = `<p class="description">${escapeHtml(error.message)}</p>`;
    return;
  }
  if (!$('launchAuditBody')) return;
  // The grid's readiness badges read the same report; let them refetch.
  document.dispatchEvent(new Event('app:launch-audit-loaded'));
  const job = result.job || {};
  const running = isJobActive(job);
  const runLabel = running
    ? t('launch_audit.running', { current: job.current ?? 0, total: job.total ?? '…' })
    : t(result.scanned ? 'launch_audit.rerun' : 'launch_audit.run');
  const controls = `<div class="health-dim-actions">
    <label class="field setup-checkbox"><input type="checkbox" id="launchAuditDeep"> ${escapeHtml(t('launch_audit.deep'))}</label>
    <button type="button" class="icon-button" id="launchAuditRun" ${running ? 'disabled aria-busy="true"' : ''}>${escapeHtml(runLabel)}</button>
  </div>`;
  if (!result.scanned) {
    host.innerHTML = `<p class="description">${escapeHtml(t('launch_audit.none'))}</p>${controls}`;
  } else {
    const totals = result.totals || {};
    const notes = [
      t('launch_audit.last_run', { date: result.computed_at ? new Date(result.computed_at).toLocaleString() : '—', total: result.game_count ?? 0 }),
      result.stale ? t('launch_audit.stale') : '',
      result.failed ? t('launch_audit.failed', { failed: result.failed }) : '',
    ].filter(Boolean);
    const groups = result.groups || [];
    host.innerHTML = `
      <p role="status"><strong>${escapeHtml(t('launch_audit.totals', { ready: totals.ready ?? 0, warning: totals.warning ?? 0, blocked: totals.blocked ?? 0 }))}</strong></p>
      ${notes.map(note => `<p class="description">${escapeHtml(note)}</p>`).join('')}
      <div class="health-dims">${groups.length ? groups.map(group => auditGroupRow(group, result.game_count)).join('') : `<p class="description">${escapeHtml(t('launch_audit.all_clear'))}</p>`}</div>
      ${controls}`;
    host.querySelectorAll('[data-audit-toggle]').forEach(button => {
      button.onclick = async () => {
        const key = button.dataset.auditToggle;
        const body = [...host.querySelectorAll('[data-audit-body]')].find(node => node.dataset.auditBody === key);
        const open = body.hidden;
        body.hidden = !open;
        button.setAttribute('aria-expanded', String(open));
        if (open && !body.dataset.loaded) {
          body.dataset.loaded = '1';
          try { await loadAuditMembers(key, 0); } catch (error) { notify(error.message); }
        }
      };
    });
    host.querySelectorAll('[data-audit-relink]').forEach(button => {
      button.onclick = () => {
        $('healthScoreDialog')?.close();
        openRepairWizard({ auditGroup: button.dataset.auditRelink });
      };
    });
    host.querySelectorAll('[data-audit-grant-app]').forEach(button => {
      button.onclick = () => grantForGroup(button.dataset.auditGrantApp, button.dataset.auditGrantFolder, Number(button.dataset.auditGrantCount) || 0, button.dataset.auditGrantKey);
    });
    host.querySelectorAll('[data-audit-install]').forEach(button => {
      button.onclick = () => installForGroup(button.dataset.auditInstall);
    });
  }
  $('launchAuditRun').onclick = () => runLaunchAudit();
  if (running) {
    _auditPoll = setTimeout(() => { if ($('healthScoreDialog')?.open) renderLaunchAudit(); }, AUDIT_POLL_MS);
  }
}

// ── H6: scheduled-rescan toast with score delta ──────────────────────────────

// The rescan toast listens on the tab's shared event stream (events.js), which
// retries a dropped connection with backoff.
export function initHealthSse() {
  if (_sseStarted) return;
  _sseStarted = true;
  subscribe('job.finished', async event => {
    let payload;
    try { payload = JSON.parse(event.data); } catch { return; }
    if (payload?.type !== 'library.health_scan' && payload?.name !== 'library-health-scan') return;
    try {
      const before = _lastScore;
      const snapshot = await fetchHealthSnapshot();
      if (typeof before === 'number' && before !== snapshot.score) {
        notify(t('health.rescan_done', { before, after: snapshot.score }));
      } else {
        notify(t('health.rescan_done_same', { score: snapshot.score }));
      }
    } catch { /* toast is best-effort */ }
  });
}
