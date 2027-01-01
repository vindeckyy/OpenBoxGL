import { $, escapeHtml } from './util.js';
import { api, notify } from './state.js';
import { subscribe, onOpen } from './events.js';
import { t } from './i18n.js';
import { JOB_ACTIVE, JOB_ATTENTION } from './machines.js';

const JOB_SSE_EVENTS = ['job.queued', 'job.progress', 'job.cancelling', 'job.finished', 'job.interrupted'];
const RECENT_MS = 30 * 24 * 60 * 60 * 1000;
const ROW_KEYS = ['job_id', 'type', 'title', 'state', 'phase', 'current', 'total', 'message', 'can_cancel', 'can_retry', 'can_resume'];

/** @type {Map<string, Record<string, unknown>>} */
const jobsById = new Map();
/** @type {Map<string, { items: object[], next_cursor: string|null }>} */
const itemPages = new Map();
/** @type {Set<string>} */
const expandedJobs = new Set();
let initialized = false;

function blankOperation(jobId) {
  return {
    job_id: jobId,
    root_job_id: jobId,
    retry_of: null,
    resume_of: null,
    type: '',
    title: '',
    state: 'queued',
    phase: '',
    current: 0,
    total: 0,
    message: '',
    created_at: null,
    updated_at: null,
    started_at: null,
    finished_at: null,
    can_cancel: false,
    can_retry: false,
    can_resume: false,
    input: {},
    checkpoint: null,
    result: null,
    error: null,
  };
}

function needsAttention(job) {
  return JOB_ATTENTION.has(job.state) && (job.can_retry || job.can_resume);
}

function isActive(job) {
  return JOB_ACTIVE.has(job.state);
}

function finishedWithinRecentWindow(job) {
  if (!job.finished_at) return true;
  return Date.now() - new Date(job.finished_at).getTime() <= RECENT_MS;
}

function isRecentCandidate(job) {
  if (job.state === 'done' || job.state === 'cancelled') return finishedWithinRecentWindow(job);
  if ((job.state === 'error' || job.state === 'partial') && !job.can_retry && !job.can_resume) {
    return finishedWithinRecentWindow(job);
  }
  return false;
}

export function partitionJobs(jobs) {
  const active = [];
  const attention = [];
  const recent = [];
  const excluded = new Set();
  for (const job of jobs) {
    if (isActive(job)) {
      active.push(job);
      excluded.add(job.job_id);
    }
  }
  for (const job of jobs) {
    if (!excluded.has(job.job_id) && needsAttention(job)) {
      attention.push(job);
      excluded.add(job.job_id);
    }
  }
  for (const job of jobs) {
    if (!excluded.has(job.job_id) && isRecentCandidate(job)) recent.push(job);
  }
  return {active, attention, recent};
}

function groupJobsByRoot(jobs) {
  const grouped = new Map();
  for (const job of jobs) {
    const root = job.root_job_id || job.job_id;
    if (!grouped.has(root)) grouped.set(root, []);
    grouped.get(root).push(job);
  }
  for (const [root, list] of grouped) {
    list.sort((a, b) => new Date(b.updated_at || 0) - new Date(a.updated_at || 0));
  }
  return grouped;
}

function filterJobs(jobs, {typeFilter = null, stateFilter = null} = {}) {
  let result = jobs;
  if (typeFilter) result = result.filter(job => job.type === typeFilter);
  if (stateFilter) result = result.filter(job => job.state === stateFilter);
  return result;
}

function jobSummaryLine(job) {
  const state = job.state;
  const result = job.result || {};
  const error = job.error || {};
  if (state === 'done' && result && Object.keys(result).length) {
    const parts = [];
    for (const key of ['added', 'merged', 'skipped', 'excluded', 'completed', 'downloaded']) {
      if (key in result) parts.push(`${result[key]} ${key}`);
    }
    if (parts.length) return `Finished — ${parts.join(', ')}`;
    return 'Finished successfully';
  }
  if (['error', 'partial', 'interrupted'].includes(state) && error && (error.message || error.code)) {
    const msg = error.message || error.code || '';
    return `Finished with ${state}: ${msg}`.trim();
  }
  if (state === 'cancelled') return 'Cancelled';
  if (state) return `Finished — ${state}`;
  return 'Finished';
}

function formatElapsed(job) {
  const start = job.started_at || job.created_at;
  if (!start) return '';
  const endMs = job.finished_at ? new Date(job.finished_at).getTime() : Date.now();
  const seconds = Math.max(0, Math.floor((endMs - new Date(start).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

function stateBadgeClass(state) {
  if (state === 'partial') return 'activity-badge-partial';
  if (state === 'done') return 'activity-badge-done';
  if (state === 'error' || state === 'interrupted') return 'activity-badge-error';
  if (state === 'cancelled') return 'activity-badge-cancelled';
  return 'activity-badge-active';
}

function stateBadgeLabel(state) {
  if (state === 'done') return 'Done ✓';
  if (state === 'partial') return 'Partial';
  return String(state || 'unknown');
}

let activityTypeFilter = '';
let activityStateFilter = '';

function ensureActivityDrawer() {
  if ($('activityDrawer')) return;
  const dialog = document.createElement('dialog');
  dialog.id = 'activityDrawer';
  dialog.className = 'activity-drawer-dialog';
  dialog.setAttribute('aria-modal', 'true');
  dialog.setAttribute('aria-labelledby', 'activityDrawerTitle');
  dialog.innerHTML = `
    <div class="dialog-head activity-drawer-head">
      <h2 id="activityDrawerTitle">Activity</h2>
      <button type="button" id="closeActivityDrawer" aria-label="Close Activity drawer">×</button>
    </div>
    <div class="activity-filters" id="activityFilters">
      <label class="field">Type <select id="activityFilterType"><option value="">All types</option><option value="import.scan">Library import</option><option value="setup.scan">Setup scan</option><option value="setup.commit">Setup commit</option><option value="media.bulk_download">Media</option><option value="metadata.match_preview">Metadata</option></select></label>
      <label class="field">State <select id="activityFilterState"><option value="">All states</option><option value="queued">Queued</option><option value="running">Running</option><option value="done">Done</option><option value="error">Error</option><option value="partial">Partial</option><option value="interrupted">Interrupted</option></select></label>
    </div>
    <div class="activity-drawer-body" id="activityDrawerBody" role="region" aria-label="Background operations">
      <section class="activity-section" data-activity-section="active">
        <h3 class="activity-section-title">Active</h3>
        <div class="activity-list" id="activityActiveList"></div>
      </section>
      <section class="activity-section" data-activity-section="attention">
        <h3 class="activity-section-title">Needs attention</h3>
        <div class="activity-list" id="activityAttentionList"></div>
      </section>
      <section class="activity-section" data-activity-section="recent">
        <h3 class="activity-section-title">Recent</h3>
        <div class="activity-list" id="activityRecentList"></div>
      </section>
      <section class="activity-section" data-activity-section="grouped" id="activityGroupedSection" hidden>
        <h3 class="activity-section-title">Grouped by run</h3>
        <div class="activity-list" id="activityGroupedList"></div>
      </section>
    </div>
  `;
  document.body.appendChild(dialog);
  $('closeActivityDrawer').onclick = () => dialog.close();
  const typeSel = $('activityFilterType');
  const stateSel = $('activityFilterState');
  if (typeSel) typeSel.onchange = () => { activityTypeFilter = typeSel.value; renderActivity(); };
  if (stateSel) stateSel.onchange = () => { activityStateFilter = stateSel.value; renderActivity(); };
}

function renderEmpty(sectionEl, message) {
  sectionEl.innerHTML = `<p class="description activity-empty">${escapeHtml(message)}</p>`;
}

const JOB_TYPE_LABELS = {
  'import.scan': 'Library import',
  'setup.scan': 'Setup scan',
  'setup.commit': 'Setup commit',
  'setup.revalidate': 'Setup check',
  'media.bulk_download': 'Media download',
  'media.bulk': 'Media download',
  'metadata.match_preview': 'Metadata match',
  'metadata.sync': 'Metadata sync',
  'storefront.auto_import': 'Storefront sync',
  'emulator.install': 'Emulator install',
};

function humanizeJobType(type) {
  const raw = String(type || '').trim();
  if (!raw) return '';
  if (JOB_TYPE_LABELS[raw]) return JOB_TYPE_LABELS[raw];
  const spaced = raw.replace(/[._-]+/g, ' ').trim();
  return spaced ? spaced[0].toUpperCase() + spaced.slice(1) : '';
}

function renderJobRow(job) {
  const progress = Number(job.total) > 0 ? `${job.current}/${job.total}` : '';
  const errorText = job.error?.message ? String(job.error.message) : '';
  const expanded = expandedJobs.has(job.job_id);
  const itemState = itemPages.get(job.job_id);
  const itemsHtml = expanded && itemState
    ? `<div class="activity-items" data-activity-items="${escapeHtml(job.job_id)}">
        ${(itemState.items || []).map(item => `<div class="activity-item" data-item-id="${escapeHtml(item.item_id)}" data-item-state="${escapeHtml(item.state)}">
          <strong>${escapeHtml(item.label)}</strong>
          <span class="activity-item-state">${escapeHtml(item.state)}</span>
          ${item.error ? `<small class="activity-item-error">${escapeHtml(item.error.message || item.error.code || '')}</small>` : ''}
        </div>`).join('')}
        ${itemState.next_cursor ? `<button type="button" class="icon-button activity-items-more" data-activity-items-more="${escapeHtml(job.job_id)}">Load more failures</button>` : ''}
      </div>`
    : '';
  const summary = jobSummaryLine(job);
  const showSummary = job.state === 'done' || job.state === 'partial' || job.state === 'error' || job.state === 'cancelled' || job.state === 'interrupted';
  const summaryHtml = showSummary ? `<p class="activity-row-summary" data-activity-summary="${escapeHtml(job.job_id)}">${escapeHtml(summary)}</p>` : '';
  const attrs = ROW_KEYS.map(key => `data-${key.replace(/_/g, '-')}="${escapeHtml(String(job[key] ?? ''))}"`).join(' ');
  const rootAttr = `data-root-job-id="${escapeHtml(String(job.root_job_id || job.job_id))}"`;
  const typeLabel = humanizeJobType(job.type);
  const titleLabel = String(job.title || typeLabel || job.job_id);
  const showType = Boolean(typeLabel) && typeLabel.toLowerCase() !== titleLabel.toLowerCase();
  return `<article class="activity-row" ${attrs} ${rootAttr}>
    <div class="activity-row-head">
      <div class="activity-row-title">
        <strong>${escapeHtml(titleLabel)}</strong>
        ${showType ? `<span class="activity-row-type">${escapeHtml(typeLabel)}</span>` : ''}
      </div>
      <span class="activity-badge ${stateBadgeClass(job.state)}" data-activity-state-badge="${escapeHtml(job.state)}">${escapeHtml(stateBadgeLabel(job.state))}</span>
    </div>
    <div class="activity-row-meta">
      <span class="activity-row-phase">${escapeHtml(job.phase || '')}</span>
      ${progress ? `<span class="activity-row-progress" role="progressbar" aria-valuemin="0" aria-valuemax="${Number(job.total)}" aria-valuenow="${Math.min(Number(job.current) || 0, Number(job.total))}" aria-valuetext="${escapeHtml(progress)}" style="--progress:${Math.round(100 * Math.min(Number(job.current) || 0, Number(job.total)) / Number(job.total))}%">${escapeHtml(progress)}</span>` : ''}
      <span class="activity-row-elapsed">${escapeHtml(formatElapsed(job))}</span>
    </div>
    ${job.message ? `<p class="activity-row-message">${escapeHtml(job.message)}</p>` : ''}
    ${errorText ? `<p class="activity-row-error">${escapeHtml(errorText)}</p>` : ''}
    ${summaryHtml}
    <div class="activity-row-actions">
      <button type="button" class="icon-button" data-activity-cancel="${escapeHtml(job.job_id)}" ${job.can_cancel ? '' : 'disabled'}>Cancel</button>
      <button type="button" class="icon-button" data-activity-retry="${escapeHtml(job.job_id)}" ${job.can_retry ? '' : 'hidden'}>Retry</button>
      <button type="button" class="icon-button" data-activity-resume="${escapeHtml(job.job_id)}" ${job.can_resume ? '' : 'hidden'}>Resume</button>
      <button type="button" class="icon-button" data-activity-toggle-items="${escapeHtml(job.job_id)}">${expanded ? 'Hide failures' : 'Show failures'}</button>
    </div>
    ${itemsHtml}
  </article>`;
}

function renderGroupedJobs(jobs) {
  const grouped = groupJobsByRoot(jobs);
  const container = $('activityGroupedList');
  const section = $('activityGroupedSection');
  if (!container || !section) return;
  const multiRuns = [...grouped.entries()].filter(([, list]) => list.length > 1);
  if (!multiRuns.length) {
    section.hidden = true;
    container.innerHTML = '';
    return;
  }
  section.hidden = false;
  const html = multiRuns.map(([root, list]) => `
    <div class="activity-group" data-root-job-id="${escapeHtml(root)}">
      <h4 class="activity-group-title">Run ${escapeHtml(root.slice(0, 8))} — ${list.length} jobs</h4>
      <div class="activity-group-jobs">${list.map(renderJobRow).join('')}</div>
    </div>
  `).join('');
  container.innerHTML = html;
}

function renderActivity() {
  ensureActivityDrawer();
  let jobs = [...jobsById.values()];
  jobs = filterJobs(jobs, {typeFilter: activityTypeFilter || null, stateFilter: activityStateFilter || null});
  const {active, attention, recent} = partitionJobs(jobs);
  const sections = [
    ['activityActiveList', active, 'No active operations.'],
    ['activityAttentionList', attention, 'Nothing needs attention.'],
    ['activityRecentList', recent, 'No recent operations in the last 30 days.'],
  ];
  for (const [id, list, emptyMessage] of sections) {
    const el = $(id);
    if (!el) continue;
    if (!list.length) renderEmpty(el, emptyMessage);
    else el.innerHTML = list.map(renderJobRow).join('');
  }
  renderGroupedJobs(jobs);
  bindActivityRowActions();
}

function bindActivityRowActions() {
  document.querySelectorAll('[data-activity-cancel]').forEach(button => {
    button.onclick = () => cancelJob(button.dataset.activityCancel, button);
  });
  document.querySelectorAll('[data-activity-retry]').forEach(button => {
    button.onclick = () => retryJob(button.dataset.activityRetry);
  });
  document.querySelectorAll('[data-activity-resume]').forEach(button => {
    button.onclick = () => resumeJob(button.dataset.activityResume);
  });
  document.querySelectorAll('[data-activity-toggle-items]').forEach(button => {
    button.onclick = () => toggleJobItems(button.dataset.activityToggleItems);
  });
  document.querySelectorAll('[data-activity-items-more]').forEach(button => {
    button.onclick = () => loadJobItems(button.dataset.activityItemsMore, {append: true});
  });
}

async function fetchAllJobs() {
  let cursor = null;
  const jobs = [];
  do {
    const query = cursor ? `?cursor=${encodeURIComponent(cursor)}&limit=100` : '?limit=100';
    const page = await api(`/api/v2/jobs${query}`);
    jobs.push(...(page.jobs || []));
    cursor = page.next_cursor || null;
  } while (cursor);
  return jobs;
}

function replaceJobs(jobs) {
  jobsById.clear();
  for (const job of jobs) jobsById.set(job.job_id, job);
  updateActivityCount();
}

function updateActivityCount() {
  const countEl = $('activityCount');
  if (!countEl) return;
  const {active, attention} = partitionJobs([...jobsById.values()]);
  const count = active.length + attention.length;
  countEl.textContent = String(count);
  countEl.hidden = count === 0;
  countEl.classList.toggle('is-attention', attention.length > 0);
}

function mergeJobPatch(jobId, patch) {
  const existing = jobsById.get(jobId) || blankOperation(jobId);
  jobsById.set(jobId, {...existing, ...patch, job_id: jobId});
  updateActivityCount();
  if ($('activityDrawer')?.open) renderActivity();
}

function onJobSse(event) {
  let payload;
  try { payload = JSON.parse(event.data); } catch { return; }
  if (!payload?.job_id) return;
  mergeJobPatch(payload.job_id, payload);
  // Refresh the snapshot on terminal events so capability flags and timestamps
  // stay authoritative without duplicating summary text into job.message (FE-56).
  if (event.type === 'job.finished') {
    refreshJobsSnapshot().catch(() => {});
  }
}

// Job events come from the tab's shared stream (events.js); a reconnect
// refreshes the snapshot so nothing finished while the stream was down is missed.
let activityEventsSubscribed = false;
function connectActivitySse() {
  if (activityEventsSubscribed) return;
  activityEventsSubscribed = true;
  subscribe(JOB_SSE_EVENTS, onJobSse);
  onOpen(() => { refreshJobsSnapshot().catch(() => {}); });
}

async function refreshJobsSnapshot() {
  // FE-118: the drawer opener and the SSE connect path both await this outside a
  // try/catch, so a failed page of jobs rejected into nothing. Report it and keep
  // whatever list is already on screen.
  let jobs;
  try {
    jobs = await fetchAllJobs();
  } catch (error) {
    notify(error.message || 'Could not load jobs');
    return;
  }
  replaceJobs(jobs);
  if ($('activityDrawer')?.open) renderActivity();
}

async function cancelJob(jobId, button) {
  if (button?.disabled) return;
  try {
    await api('/api/v2/jobs/cancel', {method: 'POST', body: JSON.stringify({job_id: jobId})});
    notify(t('notify.activity.cancel_requested'));
    await refreshJobsSnapshot();
  } catch (error) {
    notify(error.message || 'Could not cancel job');
  }
}

async function retryJob(jobId) {
  try {
    await api('/api/v2/jobs/retry', {method: 'POST', body: JSON.stringify({job_id: jobId})});
    notify(t('notify.activity.retry_queued'));
    await refreshJobsSnapshot();
  } catch (error) {
    notify(error.message || 'Could not retry job');
  }
}

async function resumeJob(jobId) {
  try {
    await api('/api/v2/jobs/resume', {method: 'POST', body: JSON.stringify({job_id: jobId})});
    notify(t('notify.activity.resume_queued'));
    await refreshJobsSnapshot();
  } catch (error) {
    notify(error.message || 'Could not resume job');
  }
}

async function loadJobItems(jobId, {append = false} = {}) {
  const existing = itemPages.get(jobId) || {items: [], next_cursor: null};
  const cursor = append ? existing.next_cursor : null;
  // Bounded error pagination: limit clamped at 50 per spec
  const query = new URLSearchParams({job_id: jobId, limit: '50'});
  if (cursor) query.set('cursor', cursor);
  // FE-118: this ran from a bare click handler, so a failed page fetch was an
  // unhandled rejection and the "more" button silently did nothing.
  let page;
  try {
    page = await api(`/api/v2/jobs/items?${query.toString()}`);
  } catch (error) {
    notify(error.message || 'Could not load job items');
    return;
  }
  const items = append ? [...existing.items, ...(page.items || [])] : (page.items || []);
  // Enforce bounded storage to avoid unbounded memory growth
  const capped = items.slice(-200);
  itemPages.set(jobId, {items: capped, next_cursor: page.next_cursor || null});
  renderActivity();
}

async function toggleJobItems(jobId) {
  if (expandedJobs.has(jobId)) {
    expandedJobs.delete(jobId);
    renderActivity();
    return;
  }
  expandedJobs.add(jobId);
  if (!itemPages.has(jobId)) await loadJobItems(jobId);
  else renderActivity();
}

export async function openActivity() {
  ensureActivityDrawer();
  await refreshJobsSnapshot();
  $('activityDrawer').showModal();
  renderActivity();
}

async function initActivity() {
  if (initialized) return;
  initialized = true;
  ensureActivityDrawer();
  await refreshJobsSnapshot();
  connectActivitySse();
  if ($('activityButton')) $('activityButton').onclick = () => openActivity();
}

queueMicrotask(() => { initActivity().catch(() => {}); });
