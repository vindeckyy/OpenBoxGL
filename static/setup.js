import { $, escapeHtml } from './util.js';
import { api, notify, AppState, nativeCaps, nativePickFolder, nativePickFile, resetQuery } from './state.js';
import { promptChoice, promptInput } from './dialogs.js';
import { openMatchReview } from './metadata.js';
import { openActivity } from './activity.js';
import { refresh } from './library.js';
import { subscribe } from './events.js';
import { isJobActive } from './machines.js';
import { t } from './i18n.js';

const SUMMARY_KEYS = [
  'library_count', 'source_coverage', 'metadata_match_percent', 'media_gaps',
  'duplicate_count', 'missing_paths', 'emulator_readiness', 'active_operations', 'next_action',
];
const STEPS = [
  { id:1, labelKey:'setup.step_overview', helpKey:'setup.help_overview', advanced:true },
  { id:2, labelKey:'setup.step_sources', helpKey:'setup.help_sources' },
  { id:3, labelKey:'setup.step_scan', helpKey:'setup.help_scan' },
  { id:4, labelKey:'setup.step_decisions', helpKey:'setup.help_decisions' },
  { id:5, labelKey:'setup.step_readiness', helpKey:'setup.help_readiness' },
  { id:6, labelKey:'setup.step_options', helpKey:'setup.help_options', advanced:true },
  { id:7, labelKey:'setup.step_confirm', helpKey:'setup.help_confirm' },
  { id:8, labelKey:'setup.step_finish', helpKey:'setup.help_finish' },
];
function visibleSteps() { return state.advanced ? STEPS : STEPS.filter(step => !step.advanced); }
// Monogram glyphs instead of emoji — stock systems without emoji fonts render tofu.
const PRIMARY_SOURCES = [
  {type: 'folder', label: 'Folder', icon: 'F'},
  {type: 'steam', label: 'Steam', icon: 'S'},
  {type: 'heroic', label: 'Heroic', icon: 'H'},
  {type: 'lutris', label: 'Lutris', icon: 'L'},
  {type: 'gameyfin', label: 'Gameyfin', icon: 'G'},
];
const MORE_SOURCES = [
  {type: 'faugus', label: 'Faugus', icon: 'Fa'},
  {type: 'xbox360', label: 'Xbox 360', icon: 'X'},
  {type: 'arcade', label: 'Arcade', icon: 'A'},
  {type: 'scummvm', label: 'ScummVM', icon: 'Sv'},
  {type: 'rpcs3', label: 'RPCS3', icon: 'R3'},
  {type: 'vita3k', label: 'Vita3K', icon: 'V3'},
];
// Import sources a platform lacks are not offered there. The source -> feature
// map mirrors the server's capability contract (ADR 0086).
const SOURCE_FEATURE = { heroic: 'heroic', lutris: 'lutris', faugus: 'faugus' };
function offeredSources(list) {
  return list.filter(source => {
    const feature = SOURCE_FEATURE[source.type];
    return !feature || nativeCaps.features?.[feature] === true;
  });
}
const MEDIA_TYPES = [
  'cover', 'background', 'screenshots', 'box_back', 'box_spine', 'box_3d',
  'clear_logo', 'fanart', 'banner', 'icon', 'title_screen', 'manual',
];

/** @type {ReturnType<typeof blankState>} */
let state = blankState();
let initialized = false;

function blankState() {
  return {
    step: 1,
    advanced: false,
    summaryError: '',
    summary: null,
    sources: [],
    moreSourcesOpen: false,
    options: {
      include_owned_uninstalled: false,
      watch_folders: false,
      metadata_sync: false,
      scrape_after_import: true,
      scrape_screenscraper_enabled: false,
      scrape_igdb_enabled: false,
      scrape_steamgrid_enabled: false,
      media_types: ['cover', 'background'],
      region_preference: 'world',
      download_limit: 0,
      replace_existing: false,
    },
    previewId: '',
    revision: 0,
    previewDoc: null,
    previewItems: [],
    previewCursor: null,
    decisions: new Map(),
    emulatorChoices: new Map(),
    preflight: null,
    importBatchId: '',
    commitCounts: null,
    finishCounts: null,
    importedGameIds: [],
    stale: false,
    busy: false,
    runningJobId: '',
    jobProgress: null,
  };
}

function ensureSetupShell() {
  const body = $('setupCenterBody');
  if (!body) return;
  if (!body.querySelector('.setup-stepper')) {
    body.innerHTML = `
      <nav class="setup-stepper" aria-label="Setup steps">
        <ol class="setup-step-list" id="setupStepList"></ol>
        <div class="setup-progress" id="setupProgress" role="progressbar" aria-valuemin="1">
          <span></span>
        </div>
        <button type="button" class="setup-advanced-toggle" id="setupAdvancedToggle" aria-expanded="false"></button>
      </nav>
      <p class="setup-help description" id="setupHelp"></p>
      <div class="setup-panel" id="setupPanel" role="region" aria-live="polite"></div>
      <div class="setup-actions dialog-actions" id="setupActions">
        <button type="button" id="setupBack">Back</button>
        <button type="button" id="setupSaveClose">Save and close</button>
        <button type="button" class="primary" id="setupContinue">Continue</button>
      </div>
    `;
  }
  $('setupBack').onclick = () => goBack();
  $('setupContinue').onclick = () => continueStep();
  $('setupSaveClose').onclick = () => saveAndClose();
  const closeBtn = $('closeSetupCenter');
  if (closeBtn) closeBtn.onclick = () => saveAndClose();
}

function renderStepList() {
  const list = $('setupStepList');
  if (!list) return;
  const visible = visibleSteps();
  const index = Math.max(1, visible.findIndex(step => step.id === state.step) + 1);
  list.innerHTML = visible.map((step, i) => `
    <li class="setup-step-item${step.id === state.step ? ' active' : ''}${step.id < state.step ? ' done' : ''}" data-setup-step="${step.id}">
      <span class="setup-step-num">${i + 1}</span>
      <span class="setup-step-label">${escapeHtml(t(step.labelKey))}</span>
    </li>
  `).join('');
  list.querySelectorAll('.setup-step-item.done').forEach(item => {
    item.onclick = () => { state.step = Number(item.dataset.setupStep); renderPanel(); };
  });
  const help = $('setupHelp');
  if (help) {
    help.hidden = state.step === 2 && state.sources.length === 0;
    help.textContent = t(STEPS.find(s => s.id === state.step)?.helpKey || 'setup.help_sources');
  }
  const progress = $('setupProgress');
  if (progress) {
    progress.setAttribute('aria-valuemax', String(visible.length));
    progress.setAttribute('aria-valuenow', String(index));
    progress.setAttribute('aria-label', t('setup.progress', { current: index, total: visible.length }));
    progress.querySelector('span').style.width = `${(index / visible.length) * 100}%`;
  }
  const toggle = $('setupAdvancedToggle');
  if (toggle) {
    toggle.textContent = t(state.advanced ? 'setup.advanced_hide' : 'setup.advanced_show');
    toggle.setAttribute('aria-expanded', String(state.advanced));
    toggle.onclick = () => { state.advanced = !state.advanced; state.step = state.advanced ? 1 : 2; renderPanel(); };
  }
}

function jobFailure(job) {
  if (!job) return '';
  if (job.state === 'error' || job.state === 'cancelled' || job.state === 'interrupted') {
    return job.error || job.message || `Job ${job.state}.`;
  }
  return '';
}

async function waitForJob(jobId, {timeoutMs = 120000, onProgress = null} = {}) {
  if (!jobId) return null;
  const deadline = Date.now() + timeoutMs;
  const sleep = () => new Promise(r => setTimeout(r, 250));
  while (Date.now() < deadline) {
    // S45: `?limit=100` then `find` by id, so a job that fell off the newest
    // hundred rows was reported as "Timed out" after two minutes even when it
    // had succeeded -- the wizard then reported a failure for work that was
    // already done, and in S46's case went on to commit an emulator choice the
    // user never made. The list is cursor-paginated, so walk the whole queue
    // rather than only its newest page.
    let cursor = null;
    do {
      const result = await api(`/api/v2/jobs?limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`);
      const jobs = result.jobs || [];
      const job = jobs.find(entry => entry.job_id === jobId);
      // Found and finished is the only success. Found and still going, or not
      // found on this page: wait, then walk the whole queue again.
      if (job && !isJobActive(job)) {
        if (onProgress) onProgress(job);
        return job;
      }
      if (job) {
        if (onProgress) onProgress(job);
        break;
      }
      cursor = result.next_cursor || null;
    } while (cursor);
    await sleep();
  }
  // The whole queue was walked and the id was never in it: the job was pruned
  // after completing. Saying "timed out" would be the same lie as before, and
  // claiming success would be worse -- this says what actually happened.
  throw new Error(`Job ${jobId} is no longer in the job queue (it finished and was pruned).`);
}

function emulatorChoicePayload() {
  return [...state.emulatorChoices.entries()].map(([candidate_id, choice]) => ({
    candidate_id,
    emulator_id: choice.emulator_id ?? null,
    adapter_id: choice.adapter_id ?? null,
    launch_setup: choice.launch_setup ?? null,
  }));
}

function candidateAction(item) {
  return state.decisions.get(item.candidate_id)?.action || item.intended_action || 'import';
}

// S27: a `review` candidate used to be posted as `import`. The server has no
// `review` decision -- it holds an unresolved ambiguity and refuses to commit
// until the user picks -- so the coercion imported exactly the games the panel
// said needed a decision. A candidate still under review sends nothing.
function decisionPayload(batch = state.previewItems) {
  return batch.filter(item => candidateAction(item) !== 'review').map(item => {
    const stored = state.decisions.get(item.candidate_id);
    const emulator = state.emulatorChoices.get(item.candidate_id);
    const action = candidateAction(item);
    const body = {
      candidate_id: item.candidate_id,
      action,
    };
    if (action === 'merge' && (stored?.merge_target || item.existing_game_target?.game_id)) {
      body.merge_target = stored?.merge_target || item.existing_game_target?.game_id;
    }
    if (stored?.platform) body.platform = stored.platform;
    if (emulator) {
      body.emulator_id = emulator.emulator_id ?? null;
      body.adapter_id = emulator.adapter_id ?? null;
      body.launch_setup = emulator.launch_setup ?? null;
    }
    return body;
  });
}

async function loadSummary() {
  try {
    state.summary = await api('/api/v2/setup/summary');
    state.summaryError = '';
    return state.summary;
  } catch (error) {
    state.summaryError = error.message || t('setup.summary_error');
    return null;
  }
}

async function loadPreviewDocument() {
  if (!state.previewId) return null;
  state.previewDoc = await api(`/api/v2/setup/preview?preview_id=${encodeURIComponent(state.previewId)}`);
  state.revision = state.previewDoc.revision || state.revision;
  return state.previewDoc;
}

async function loadPreviewItems({append = false} = {}) {
  if (!state.previewId) return [];
  const cursorPart = state.previewCursor ? `&cursor=${encodeURIComponent(state.previewCursor)}` : '';
  const page = await api(`/api/v2/setup/preview/items?preview_id=${encodeURIComponent(state.previewId)}&limit=200${cursorPart}`);
  const items = page.items || [];
  state.previewItems = append ? [...state.previewItems, ...items] : items;
  state.previewCursor = page.next_cursor || null;
  state.revision = page.revision || state.revision;
  return items;
}

async function postDecisions(items) {
  if (!items.length) return;
  await api('/api/v2/setup/preview/decisions', {
    method: 'POST',
    body: JSON.stringify({preview_id: state.previewId, items}),
  });
}

// parity_launch_doctor.py rejects more than 200 identities per request, so a
// library larger than that used to fail the whole readiness step.
const PREFLIGHT_BATCH_LIMIT = 200;

async function runPreflightBatch(candidates) {
  const items = candidates.map(item => {
    const emulator = state.emulatorChoices.get(item.candidate_id) || {};
    const path = item.source?.path || '';
    return {
      game_id: null,
      candidate: {
        candidate_id: item.candidate_id,
        preview_id: state.previewId,
        path,
        // FE-90: Step 4 lets the user disambiguate the platform of a shared disc
        // image. The preflight ignored that pick and checked `detected_platform`,
        // so the readiness row described a different platform than the import.
        platform: state.decisions.get(item.candidate_id)?.platform || item.detected_platform,
        emulator_id: emulator.emulator_id ?? item.selected_emulator_id ?? null,
        adapter_id: emulator.adapter_id ?? item.selected_adapter_id ?? null,
        archive_member: null,
      },
    };
  });
  const merged = { totals: { ready: 0, warning: 0, blocked: 0 }, by_platform: [], results: [] };
  if (!items.length) {
    state.preflight = merged;
    return merged;
  }
  const platforms = new Map();
  for (let start = 0; start < items.length; start += PREFLIGHT_BATCH_LIMIT) {
    const chunk = await api('/api/v2/launch/preflight/batch', {
      method: 'POST',
      body: JSON.stringify({ items: items.slice(start, start + PREFLIGHT_BATCH_LIMIT), fail_on_blocked: false }),
    });
    for (const [key, value] of Object.entries(chunk?.totals || {})) {
      merged.totals[key] = (Number(merged.totals[key]) || 0) + (Number(value) || 0);
    }
    // Rust answers `by_platform` as an object and Python as an array; the
    // normalizer accepts both, and the merged answer is always an array.
    for (const row of byPlatformRows(chunk)) {
      const entry = platforms.get(row.platform) || { platform: row.platform, ready: 0, total: 0 };
      entry.ready += row.ready;
      entry.total += row.total;
      platforms.set(row.platform, entry);
    }
    merged.results.push(...(Array.isArray(chunk?.results) ? chunk.results : []));
  }
  merged.by_platform = [...platforms.values()];
  state.preflight = merged;
  return merged;
}

function selectedImportCandidates() {
  return state.previewItems.filter(item => {
    const action = candidateAction(item);
    return action === 'import' || action === 'merge';
  });
}

function reviewCandidates() {
  return state.previewItems.filter(item => candidateAction(item) === 'review');
}

function renderOverview() {
  const summary = state.summary || {};
  const next = summary.next_action || {};
  const readiness = summary.emulator_readiness || {};
  const coverage = (summary.source_coverage || []).map(row => `${escapeHtml(row.label || row.source_id)}: ${row.game_count ?? 0}`).join(' · ') || 'None';
  const error = state.summaryError ? `
      <div class="setup-error" role="status">
        <p>${escapeHtml(state.summaryError)}</p>
        <button type="button" class="icon-button" id="setupSummaryRetry">${escapeHtml(t('setup.summary_retry'))}</button>
      </div>` : '';
  return `
    <div class="setup-overview" data-setup-panel="overview">
      ${error}
      <div class="setup-summary-grid">
        <div class="setup-stat" data-summary-key="library_count"><span class="setup-stat-label">${escapeHtml(t('setup.metric_games'))}</span><strong>${summary.library_count ?? 0}</strong></div>
        <div class="setup-stat" data-summary-key="metadata_match_percent"><span class="setup-stat-label">${escapeHtml(t('setup.metric_details'))}</span><strong>${summary.metadata_match_percent ?? 0}%</strong></div>
        <div class="setup-stat" data-summary-key="media_gaps"><span class="setup-stat-label">${escapeHtml(t('setup.metric_artwork'))}</span><strong>${summary.media_gaps ?? 0}</strong></div>
        <div class="setup-stat" data-summary-key="duplicate_count"><span class="setup-stat-label">${escapeHtml(t('setup.metric_duplicates'))}</span><strong>${summary.duplicate_count ?? 0}</strong></div>
        <div class="setup-stat" data-summary-key="missing_paths"><span class="setup-stat-label">${escapeHtml(t('setup.metric_missing'))}</span><strong>${summary.missing_paths ?? 0}</strong></div>
        <div class="setup-stat" data-summary-key="active_operations"><span class="setup-stat-label">${escapeHtml(t('setup.metric_operations'))}</span><strong>${summary.active_operations ?? 0}</strong></div>
      </div>
      <div class="setup-stat wide" data-summary-key="source_coverage">
        <span class="setup-stat-label">${escapeHtml(t('setup.metric_sources'))}</span><strong>${coverage}</strong>
      </div>
      <div class="setup-stat wide" data-summary-key="emulator_readiness">
        <span class="setup-stat-label">${escapeHtml(t('setup.metric_emulators'))}</span>
        <strong>Ready ${readiness.ready ?? 0} · Warning ${readiness.warning ?? 0} · Blocked ${readiness.blocked ?? 0}</strong>
      </div>
      <div class="setup-next-action" data-summary-key="next_action">
        <p class="description">${escapeHtml(t('setup.recommended_next'))}</p>
        <button type="button" class="primary setup-next-action-btn" data-next-step="${next.step || 2}">${escapeHtml(next.label || t('setup.advanced_show'))}</button>
      </div>
    </div>
  `;
}

function renderSources() {
  const selected = new Set(state.sources.map(s => s.type));
  const renderCard = source => `
    <button type="button" class="setup-source-card${selected.has(source.type) ? ' selected' : ''}" data-source-key="${escapeHtml(source.type)}">
      <span class="setup-source-icon" aria-hidden="true">${escapeHtml(source.icon || '')}</span>
      <span class="setup-source-label">${escapeHtml(source.label)}</span>
    </button>
  `;
  const selectedList = state.sources.length
    ? `<ul class="setup-source-selected">${state.sources.map((s, index) => `<li>${escapeHtml(s.label || s.type)}${s.path ? `: ${escapeHtml(s.path)}` : ''} <button type="button" class="setup-source-remove" data-remove-source="${index}" aria-label="Remove ${escapeHtml(s.label || s.type)}">×</button></li>`).join('')}</ul>`
    : '<p class="description setup-empty">No sources selected yet.</p>';
  return `
    <div class="setup-sources" data-setup-panel="sources">
      ${state.sources.length === 0 ? `<div class="setup-welcome">
        <p class="setup-kicker">${escapeHtml(t('setup.welcome_kicker'))}</p>
        <h3 class="setup-section-title">${escapeHtml(t('setup.welcome_sources_title'))}</h3>
        <p class="description">${escapeHtml(t('setup.welcome_sources_body'))}</p>
      </div>` : ''}
      <h3 class="setup-section-title">Detected &amp; common sources</h3>
      <div class="setup-source-grid">${offeredSources(PRIMARY_SOURCES).map(renderCard).join('')}</div>
      <details class="setup-more-sources"${state.moreSourcesOpen ? ' open' : ''}>
        <summary>More sources</summary>
        <div class="setup-source-grid">${offeredSources(MORE_SOURCES).map(renderCard).join('')}</div>
      </details>
      <h3 class="setup-section-title">Selected sources</h3>
      ${selectedList}
      <label class="field setup-checkbox"><input type="checkbox" id="setupIncludeUninstalled" ${state.options.include_owned_uninstalled ? 'checked' : ''}> Include owned but uninstalled storefront games</label>
      <label class="field setup-checkbox"><input type="checkbox" id="setupWatchFolders" ${state.options.watch_folders ? 'checked' : ''}> Add folder to watched folders after import</label>
    </div>
  `;
}

function renderPreviewRow(item) {
  const warnings = (item.warnings || []).map(w => escapeHtml(w.message || w.code || '')).join('; ');
  const choices = (item.emulator_choices || []).map(c => escapeHtml(c.label || c.adapter_id || '')).join(', ');
  const target = item.existing_game_target
    ? `${escapeHtml(item.existing_game_target.title || '')} (${escapeHtml(item.existing_game_target.game_id || '')})`
    : '—';
  const mergeDiff = (item.merge_diff || []).map(row => `
    <div class="setup-merge-field" data-merge-field="${escapeHtml(row.field)}">
      <span class="setup-merge-label">${escapeHtml(row.field)}</span>
      <span class="setup-merge-current">${escapeHtml(String(row.current ?? '—'))}</span>
      <span class="setup-merge-proposed">${escapeHtml(String(row.proposed ?? '—'))}</span>
      <span class="setup-merge-effect">${escapeHtml(row.effect || '')}</span>
    </div>
  `).join('');
  return `
    <article class="setup-preview-row" data-candidate-id="${escapeHtml(item.candidate_id)}" data-intended-action="${escapeHtml(item.intended_action || '')}">
      <div class="setup-preview-head">
        <strong>${escapeHtml(item.detected_title || 'Untitled')}</strong>
        <span class="setup-preview-platform">${escapeHtml(item.detected_platform || 'Unknown')}</span>
        <span class="setup-preview-action">${escapeHtml(item.intended_action || '')}</span>
      </div>
      <div class="setup-preview-meta">
        <span data-preview-key="source">${escapeHtml(item.source?.path || item.source?.label || item.source?.type || '')}</span>
        <span data-preview-key="target">${target}</span>
      </div>
      ${warnings ? `<p class="setup-preview-warnings" data-preview-key="warnings">${warnings}</p>` : ''}
      ${choices ? `<p class="setup-preview-choices" data-preview-key="emulator_choices">${choices}</p>` : ''}
      ${mergeDiff ? `<div class="setup-merge-diff" data-preview-key="merge_diff">${mergeDiff}</div>` : ''}
    </article>
  `;
}

function renderLiveProgressBlock(defaultLabel) {
  const prog = state.jobProgress || {};
  const total = Number(prog.total) || 0;
  const current = Number(prog.current) || 0;
  const indeterminate = total <= 0;
  const pct = total > 0 ? Math.min(100, Math.max(0, Math.round((current / total) * 100))) : 35;
  const countText = total > 0 ? `${Math.min(current, total)} / ${total}` : '';
  const phase = String(prog.phase || '').trim();
  const detail = String(prog.current_path || prog.source_path || prog.message || '').trim();
  const ariaValue = indeterminate ? '' : ` aria-valuenow="${pct}" aria-valuetext="${escapeHtml(countText || `${pct}%`)}"`;
  return `<div class="import-progress-card setup-live-progress" id="setupLiveProgress" role="status" aria-live="polite">
    <div class="import-progress-head">
      <strong id="setupLiveProgressTitle">${escapeHtml(phase ? `${defaultLabel} · ${phase}` : defaultLabel)}</strong>
      <span class="description" id="setupLiveProgressCount">${escapeHtml(countText)}</span>
    </div>
    <div class="import-progress-bar${indeterminate ? ' is-indeterminate' : ''}" id="setupLiveProgressBar" role="progressbar" aria-valuemin="0" aria-valuemax="100"${ariaValue} style="--progress:${pct}%"><span class="import-progress-fill"></span></div>
    <p class="description import-progress-path" id="setupLiveProgressDetail"${detail ? '' : ' hidden'}>${escapeHtml(detail)}</p>
  </div>`;
}

function updateSetupLiveStatus() {
  const host = $('setupLiveProgress');
  if (!host || !state.busy) return;
  const prog = state.jobProgress || {};
  const total = Number(prog.total) || 0;
  const current = Number(prog.current) || 0;
  const indeterminate = total <= 0;
  const pct = total > 0 ? Math.min(100, Math.max(0, Math.round((current / total) * 100))) : 35;
  const countText = total > 0 ? `${Math.min(current, total)} / ${total}` : '';
  const defaultLabel = state.step === 7 ? t('setup.commit_in_progress') : t('setup.scan_in_progress');
  const titleEl = $('setupLiveProgressTitle');
  if (titleEl) titleEl.textContent = prog.phase ? `${defaultLabel} · ${prog.phase}` : defaultLabel;
  const countEl = $('setupLiveProgressCount');
  if (countEl) countEl.textContent = countText;
  const bar = $('setupLiveProgressBar');
  if (bar) {
    bar.classList.toggle('is-indeterminate', indeterminate);
    bar.style.setProperty('--progress', `${pct}%`);
    if (indeterminate) {
      bar.removeAttribute('aria-valuenow');
      bar.removeAttribute('aria-valuetext');
    } else {
      bar.setAttribute('aria-valuenow', String(pct));
      bar.setAttribute('aria-valuetext', countText || `${pct}%`);
    }
  }
  const detail = String(prog.current_path || prog.source_path || prog.message || '').trim();
  const detailEl = $('setupLiveProgressDetail');
  if (detailEl) {
    detailEl.textContent = detail;
    detailEl.hidden = !detail;
  }
}

function renderPreview() {
  const doc = state.previewDoc || {};
  const counts = doc.counts || {};
  const countText = Object.entries(counts).map(([k, v]) => `${escapeHtml(k)}: ${v}`).join(' · ') || 'No counts yet';
  const humanMessage = doc.message ? `<p class="setup-preview-message" data-preview-message>${escapeHtml(doc.message)}</p>` : '';
  const progressCopy = doc.scanned_entries
    ? `<p class="setup-progress-copy">Found ${doc.scanned_entries} games${counts.ambiguities ? ` — ${counts.ambiguities} need your pick` : ''}${counts.unsupported ? ` · ${counts.unsupported} unsupported` : ''}</p>`
    : '';
  const rows = state.previewItems.map(item => {
    const chips = (item.emulator_choices || [])
      .map((choice, index) => ({ choice, index }))
      .filter(({ choice }) => choice.flatpak_app_id)
      .map(({ choice, index }) => `
      <button type="button" class="setup-install-chip" data-install-chip="${escapeHtml(choice.flatpak_app_id)}" data-candidate-id="${escapeHtml(item.candidate_id)}" data-choice-index="${index}" data-adapter-id="${escapeHtml(choice.adapter_id)}" data-emulator-id="${escapeHtml(choice.emulator_id)}">Install ${escapeHtml(choice.label || choice.adapter_id)} →</button>
    `).join('');
    return renderPreviewRow(item) + (chips ? `<div class="setup-preview-chips">${chips}</div>` : '');
  }).join('');
  const status = state.busy ? renderLiveProgressBlock(t('setup.scan_in_progress')) : '';
  return `
    <div class="setup-preview" data-setup-panel="preview">
      ${status}
      ${humanMessage}
      ${progressCopy}
      <p class="setup-preview-counts">${countText}</p>
      <div class="setup-preview-list">${rows || (state.previewDoc ? '<p class="description setup-empty">Scan finished — no importable games found in the selected sources. Go back to Sources to add more.</p>' : '<p class="description setup-empty">No preview items yet. Continue to start a scan.</p>')}</div>
      ${state.previewCursor ? '<button type="button" class="setup-load-more" id="setupLoadMorePreview">Load more</button>' : ''}
    </div>
  `;
}

function renderDecisions() {
  const rows = state.previewItems.map(item => {
    const current = state.decisions.get(item.candidate_id)?.action || item.intended_action || 'import';
    const options = ['import', 'merge', 'skip', 'exclude'];
    const choosing = (item.platform_options || []).length > 0 && !item.detected_platform && !state.decisions.get(item.candidate_id)?.platform;
    const picked = state.decisions.get(item.candidate_id)?.platform || item.detected_platform || '';
    // A disc file several systems share waits for its platform; no action is offered until then.
    const platformField = (item.platform_options || []).length ? `
        <label class="field">${escapeHtml(t('setup.platform_label'))}
          <select class="setup-decision-platform" data-candidate-id="${escapeHtml(item.candidate_id)}">
            <option value="">${escapeHtml(t('setup.platform_choose'))}</option>
            ${item.platform_options.map(opt => `<option value="${escapeHtml(opt)}"${opt === picked ? ' selected' : ''}>${escapeHtml(opt)}</option>`).join('')}
          </select>
        </label>` : '';
    return `
      <div class="setup-decision-row" data-candidate-id="${escapeHtml(item.candidate_id)}">
        <div class="setup-decision-head">
          <strong>${escapeHtml(item.detected_title || '')}</strong>
          <span>${escapeHtml(item.detected_platform || '')}</span>
        </div>
        ${platformField}
        ${choosing ? '' : `<label class="field">Action
          <select class="setup-decision-action" data-candidate-id="${escapeHtml(item.candidate_id)}">
            ${options.map(opt => `<option value="${opt}"${opt === current ? ' selected' : ''}>${opt}</option>`).join('')}
          </select>
        </label>`}
        ${(item.merge_diff || []).length ? `<div class="setup-merge-diff compact">${(item.merge_diff || []).map(row => `<div class="setup-merge-field"><span>${escapeHtml(row.field)}</span><span>${escapeHtml(String(row.current ?? ''))}</span><span>→</span><span>${escapeHtml(String(row.proposed ?? ''))}</span></div>`).join('')}</div>` : ''}
      </div>
    `;
  }).join('');
  return `
    <div class="setup-decisions" data-setup-panel="decisions">
      <p class="description">Default safe additions import automatically. Resolve ambiguities explicitly.</p>
      <div class="setup-decision-list">${rows || '<p class="description setup-empty">No decisions needed.</p>'}</div>
    </div>
  `;
}

// Rust sends by_platform as an object keyed by platform, Python as an array of
// rows, and pre-3.2.1 payloads omit `total`; accept all three so Step 5 renders
// instead of throwing on `.map`.
function byPlatformRows(preflight) {
  const raw = preflight?.by_platform;
  const rows = Array.isArray(raw)
    ? raw
    : (raw && typeof raw === 'object' ? Object.entries(raw).map(([platform, row]) => ({...row, platform: row?.platform || platform})) : []);
  return rows.filter(row => row && typeof row === 'object').map(row => {
    const ready = Number(row.ready) || 0;
    const total = Number(row.total ?? ready + (Number(row.warning) || 0) + (Number(row.blocked) || 0)) || 0;
    return {platform: row.platform || 'Unknown', ready, total};
  });
}

function renderReadiness() {
  const preflight = state.preflight || {};
  const totals = preflight.totals || {};
  const byPlatform = byPlatformRows(preflight).map(row => `${escapeHtml(row.platform)}: ${row.ready}/${row.total}`).join(' · ');
  const progressCopy = state.previewDoc?.message ? `<p class="setup-readiness-progress">${escapeHtml(state.previewDoc.message)}</p>` : '';
  const results = (preflight.results || []).map(result => {
    const checks = (result.checks || []).map(check => `
      <li class="setup-check" data-check-code="${escapeHtml(check.code || '')}">
        <strong>${escapeHtml(check.code || '')}</strong> — ${escapeHtml(check.message || '')}
        ${(check.remediations || []).map(r => `<span class="setup-remediation">${escapeHtml(r.label || r.id || '')}</span>`).join('')}
      </li>
    `).join('');
    const item = state.previewItems.find(row => row.candidate_id === result.candidate_id);
    const choiceOptions = (item?.emulator_choices || []).map((choice, index) => {
      const selected = state.emulatorChoices.get(result.candidate_id);
      const isSelected = selected?.adapter_id === choice.adapter_id && selected?.launch_setup === 'adapter';
      return `<option value="adapter:${index}"${isSelected ? ' selected' : ''}>Use ${escapeHtml(choice.label || choice.adapter_id || 'adapter')}</option>`;
    }).join('');
    const flatpakChoice = (item?.emulator_choices || []).find(c => c.flatpak_app_id);
    const chosenSetup = state.emulatorChoices.get(result.candidate_id)?.launch_setup;
    const installSelected = chosenSetup === 'install_flatpak' || chosenSetup === 'installed';
    const keepCustomSelected = chosenSetup === 'keep_custom';
    const incompleteSelected = chosenSetup === 'incomplete';
    // FE-90: the chip was bound to `adapter:N`, so "Install <emulator>" only ever
    // selected an adapter — the Flatpak install behind `install_flatpak` never ran.
    const recommendChips = (item?.emulator_choices || []).map((choice, index) => `
      <button type="button" class="setup-emulator-chip" data-emulator-chip="${escapeHtml(choice.adapter_id)}" data-candidate-id="${escapeHtml(result.candidate_id || '')}" data-choice-index="${index}" data-launch-setup="${choice.flatpak_app_id ? 'install_flatpak' : 'adapter'}">Install ${escapeHtml(choice.label || choice.adapter_id)}</button>
    `).join('');
    return `
      <article class="setup-readiness-row" data-candidate-id="${escapeHtml(result.candidate_id || '')}" data-preflight-status="${escapeHtml(result.status || '')}">
        <div class="setup-readiness-head">
          <strong>${escapeHtml(item?.detected_title || result.candidate_id || result.game_id || 'Candidate')}</strong>
          <span class="setup-readiness-status">${escapeHtml(result.status || '')}</span>
        </div>
        <ul class="setup-check-list">${checks || '<li>No checks</li>'}</ul>
        ${recommendChips ? `<div class="setup-recommend-chips">${recommendChips}</div>` : ''}
        <label class="field">${escapeHtml(t('setup.emulator_choice'))}
          <select class="setup-emulator-choice" data-candidate-id="${escapeHtml(result.candidate_id || '')}">
            <option value="">—</option>
            ${choiceOptions}
            ${flatpakChoice ? `<option value="install_flatpak"${installSelected ? ' selected' : ''}>Install Flatpak (${escapeHtml(flatpakChoice.flatpak_app_id || '')})</option>` : ''}
            <option value="keep_custom"${keepCustomSelected ? ' selected' : ''}>Keep custom launch</option>
            <option value="incomplete"${incompleteSelected ? ' selected' : ''}>Import incomplete (not launch-ready)</option>
          </select>
        </label>
      </article>
    `;
  }).join('');
  return `
    <div class="setup-readiness" data-setup-panel="readiness">
      ${progressCopy}
      <div class="setup-preflight-totals">
        <span>Ready ${totals.ready ?? 0}</span>
        <span>Warning ${totals.warning ?? 0}</span>
        <span>Blocked ${totals.blocked ?? 0}</span>
      </div>
      <p class="setup-by-platform">${byPlatform || 'No platform breakdown yet.'}</p>
      <div class="setup-readiness-list">${results || `<p class="description setup-empty">${escapeHtml(t('setup.launch_check_failed'))}</p>`}</div>
      <button type="button" class="setup-run-preflight" id="setupRunPreflight">${escapeHtml(t('setup.run_launch_check'))}</button>
    </div>
  `;
}

function renderOptions() {
  const mediaChecks = MEDIA_TYPES.map(type => `
    <label class="setup-media-type"><input type="checkbox" data-media-type="${type}" ${state.options.media_types.includes(type) ? 'checked' : ''}> ${escapeHtml(type.replace(/_/g, ' '))}</label>
  `).join('');
  return `
    <div class="setup-options" data-setup-panel="options">
      <label class="field setup-checkbox"><input type="checkbox" id="setupMetadataSync" ${state.options.metadata_sync ? 'checked' : ''}> Download / update LaunchBox metadata database after import</label>
      <label class="field setup-checkbox"><input type="checkbox" id="setupScrapeAfterImport" ${state.options.scrape_after_import ? 'checked' : ''}> Automatically match metadata and download media after import</label>
      <fieldset class="setup-fieldset">
        <legend>Online providers for automatic matching (optional; each needs its credentials configured in Settings)</legend>
        <label class="field setup-checkbox"><input type="checkbox" id="setupScrapeScreenscraper" ${state.options.scrape_screenscraper_enabled ? 'checked' : ''}> ScreenScraper (dual ROM-hash match)</label>
        <label class="field setup-checkbox"><input type="checkbox" id="setupScrapeIgdb" ${state.options.scrape_igdb_enabled ? 'checked' : ''}> IGDB (exact title match)</label>
        <label class="field setup-checkbox"><input type="checkbox" id="setupScrapeSteamgrid" ${state.options.scrape_steamgrid_enabled ? 'checked' : ''}> SteamGridDB (missing artwork fill)</label>
      </fieldset>
      <fieldset class="setup-fieldset">
        <legend>Media types to download (fill missing only by default; uncheck all to match metadata without downloading media)</legend>
        <div class="setup-media-grid">${mediaChecks}</div>
      </fieldset>
      <label class="field">Region preference
        <select id="setupRegionPreference">
          <option value="world"${state.options.region_preference === 'world' ? ' selected' : ''}>World</option>
          <option value="us"${state.options.region_preference === 'us' ? ' selected' : ''}>United States</option>
          <option value="eu"${state.options.region_preference === 'eu' ? ' selected' : ''}>Europe</option>
          <option value="jp"${state.options.region_preference === 'jp' ? ' selected' : ''}>Japan</option>
        </select>
      </label>
      <label class="field">Download limit (0 = no limit)
        <input type="number" id="setupDownloadLimit" min="0" value="${state.options.download_limit || 0}">
      </label>
      <label class="field setup-checkbox"><input type="checkbox" id="setupReplaceExisting" ${state.options.replace_existing ? 'checked' : ''}> Replace existing metadata/media (explicit opt-in)</label>
    </div>
  `;
}

function renderConfirm() {
  const humanMessage = state.previewDoc?.message ? `<p class="setup-confirm-message">${escapeHtml(state.previewDoc.message)}</p>` : '';
  const staleNudge = state.stale
    ? `<p class="setup-stale" role="alert">${escapeHtml(t('setup.stale'))}</p><p class="description setup-revalidate-nudge">${escapeHtml(t('setup.stale_body'))}</p>`
    : `<p class="description setup-revalidate-hint">${escapeHtml(t('setup.confirm_body'))}</p>`;
  return `
    <div class="setup-confirm" data-setup-panel="confirm">
      ${humanMessage}
      ${staleNudge}
      <div class="setup-confirm-summary">
        <p>Candidates: <strong>${state.previewItems.length}</strong></p>
        <p>Import actions: <strong>${selectedImportCandidates().length}</strong></p>
        ${reviewCandidates().length ? `<p>Still need a decision (not imported): <strong>${reviewCandidates().length}</strong></p>` : ''}
      </div>
      ${state.stale ? `<button type="button" class="primary setup-revalidate" id="setupRevalidate">${escapeHtml(t('setup.rescan'))}</button>` : `<button type="button" class="icon-button setup-revalidate" id="setupRevalidate">${escapeHtml(t('setup.rescan'))}</button>`}
      ${state.busy ? renderLiveProgressBlock(t('setup.commit_in_progress')) : ''}
    </div>
  `;
}

function renderFinish() {
  const counts = state.finishCounts || state.commitCounts || {};
  const keys = ['added', 'merged', 'skipped', 'unmatched', 'media_complete', 'launch_ready', 'warning', 'failed'];
  const countCards = keys.map(key => `
    <div class="setup-finish-stat" data-finish-key="${key}">
      <span class="setup-stat-label">${escapeHtml(key.replace(/_/g, ' '))}</span>
      <strong>${counts[key] ?? 0}</strong>
    </div>
  `).join('');
  return `
    <div class="setup-finish" data-setup-panel="finish">
      <div class="setup-finish-counts">${countCards}</div>
      ${(counts.added ?? 0) + (counts.merged ?? 0) === 0 ? '<p class="description">No games were imported — open Activity Center for details, or go Back to adjust sources.</p>' : ''}
      <div class="setup-finish-actions">
        ${(counts.added ?? 0) + (counts.merged ?? 0) > 0 ? '<button type="button" class="primary" id="setupViewImported">View imported games</button>' : ''}
        ${(counts.unmatched ?? 0) > 0 ? '<button type="button" id="setupReviewMetadata">Review unmatched metadata</button>' : ''}
        ${((counts.warning ?? 0) + (counts.failed ?? 0)) > 0 ? '<button type="button" id="setupFixLaunch">Fix launch blockers</button>' : ''}
        ${(counts.failed ?? 0) > 0 ? '<button type="button" id="setupRetryWork">Retry failed work</button>' : ''}
        <button type="button" id="setupOpenActivity">Open Activity Center</button>
      </div>
    </div>
  `;
}

function renderPanel() {
  renderStepList();
  const panel = $('setupPanel');
  if (!panel) return;
  const renderers = {
    1: renderOverview,
    2: renderSources,
    3: renderPreview,
    4: renderDecisions,
    5: renderReadiness,
    6: renderOptions,
    7: renderConfirm,
    8: renderFinish,
  };
  panel.innerHTML = renderers[state.step]?.() || '';
  bindPanelEvents();
  const back = $('setupBack');
  const cont = $('setupContinue');
  if (back) back.disabled = visibleSteps().findIndex(step => step.id === state.step) <= 0 || state.busy;
  if (cont) {
    cont.disabled = state.busy || (state.step === 2 && state.sources.length === 0);
    cont.textContent = state.step >= 8 ? 'Done' : 'Continue';
  }
}

function bindPanelEvents() {
  const retry = $('setupSummaryRetry');
  if (retry) retry.onclick = async () => {
    state.busy = true;
    await loadSummary();
    state.busy = false;
    renderPanel();
  };
  document.querySelectorAll('.setup-next-action-btn').forEach(btn => {
    btn.onclick = () => {
      const step = Number(btn.dataset.nextStep || 2);
      state.step = step;
      renderPanel();
    };
  });
  document.querySelectorAll('.setup-source-card').forEach(btn => {
    btn.onclick = () => addSource(btn.dataset.sourceKey);
  });
  document.querySelectorAll('[data-remove-source]').forEach(btn => {
    btn.onclick = () => { state.sources.splice(Number(btn.dataset.removeSource), 1); renderPanel(); };
  });
  const moreSources = document.querySelector('.setup-more-sources');
  if (moreSources) moreSources.addEventListener('toggle', () => { state.moreSourcesOpen = moreSources.open; });
  const includeUninstalled = $('setupIncludeUninstalled');
  if (includeUninstalled) includeUninstalled.onchange = () => { state.options.include_owned_uninstalled = includeUninstalled.checked; };
  const watchFolders = $('setupWatchFolders');
  if (watchFolders) watchFolders.onchange = () => { state.options.watch_folders = watchFolders.checked; };
  const loadMore = $('setupLoadMorePreview');
  if (loadMore) loadMore.onclick = async () => { await loadPreviewItems({append: true}); renderPanel(); };
  document.querySelectorAll('.setup-decision-action').forEach(select => {
    select.onchange = () => {
      const id = select.dataset.candidateId;
      const existing = state.decisions.get(id) || {};
      state.decisions.set(id, {...existing, action: select.value});
    };
  });
  document.querySelectorAll('.setup-decision-platform').forEach(select => {
    select.onchange = () => {
      const id = select.dataset.candidateId;
      if (!select.value) {
        // Back to waiting for a platform: nothing is decided until one is picked.
        const {action, platform, ...rest} = state.decisions.get(id) || {};
        state.decisions.set(id, rest);
      } else {
        state.decisions.set(id, {...(state.decisions.get(id) || {}), platform: select.value, action: 'import'});
      }
      renderPanel();
    };
  });
  const runPreflight = $('setupRunPreflight');
  if (runPreflight) runPreflight.onclick = () => runReadinessStep({manual: true});
  document.querySelectorAll('.setup-emulator-choice').forEach(select => {
    select.onchange = () => applyEmulatorChoice(select.dataset.candidateId, select.value);
  });
  document.querySelectorAll('[data-install-chip]').forEach(btn => {
    // FE-90: this chip is only rendered for a Flatpak-capable choice, but the
    // handler selected the adapter — the install it promises never ran.
    btn.onclick = () => applyEmulatorChoice(btn.dataset.candidateId, 'install_flatpak', Number(btn.dataset.choiceIndex));
  });
  document.querySelectorAll('[data-emulator-chip]').forEach(btn => {
    // FE-90: same for the readiness chips — a Flatpak-capable choice installs.
    btn.onclick = () => {
      const index = Number(btn.dataset.choiceIndex);
      applyEmulatorChoice(btn.dataset.candidateId, btn.dataset.launchSetup === 'install_flatpak' ? 'install_flatpak' : `adapter:${index}`, index);
    };
  });
  const metadataSync = $('setupMetadataSync');
  if (metadataSync) metadataSync.onchange = () => { state.options.metadata_sync = metadataSync.checked; };
  const scrapeAfterImport = $('setupScrapeAfterImport');
  if (scrapeAfterImport) scrapeAfterImport.onchange = () => { state.options.scrape_after_import = scrapeAfterImport.checked; };
  for (const [id, key] of [['setupScrapeScreenscraper', 'scrape_screenscraper_enabled'], ['setupScrapeIgdb', 'scrape_igdb_enabled'], ['setupScrapeSteamgrid', 'scrape_steamgrid_enabled']]) {
    const box = $(id);
    if (box) box.onchange = () => { state.options[key] = box.checked; };
  }
  const replaceExisting = $('setupReplaceExisting');
  if (replaceExisting) replaceExisting.onchange = () => { state.options.replace_existing = replaceExisting.checked; };
  const region = $('setupRegionPreference');
  if (region) region.onchange = () => { state.options.region_preference = region.value; };
  const limit = $('setupDownloadLimit');
  if (limit) limit.onchange = () => { state.options.download_limit = Number(limit.value) || 0; };
  document.querySelectorAll('[data-media-type]').forEach(input => {
    input.onchange = () => {
      const types = new Set(state.options.media_types);
      if (input.checked) types.add(input.dataset.mediaType);
      else types.delete(input.dataset.mediaType);
      state.options.media_types = [...types];
    };
  });
  const revalidate = $('setupRevalidate');
  if (revalidate) revalidate.onclick = () => revalidatePreview();
  const viewImported = $('setupViewImported');
  if (viewImported) viewImported.onclick = () => viewImportedGames();
  const reviewMeta = $('setupReviewMetadata');
  if (reviewMeta) reviewMeta.onclick = () => { openMatchReview({import_batch_id: state.importBatchId}); };
  const fixLaunch = $('setupFixLaunch');
  if (fixLaunch) fixLaunch.onclick = () => { state.step = 5; renderPanel(); };
  const retryWork = $('setupRetryWork');
  if (retryWork) retryWork.onclick = () => openActivity();
  const openAct = $('setupOpenActivity');
  if (openAct) openAct.onclick = () => openActivity();
}

function pushSource(entry) {
  if (state.sources.some(s => s.id === entry.id)) {
    notify('info', `${entry.label || entry.type} is already in the source list`);
    return;
  }
  state.sources.push(entry);
  renderPanel();
}

async function addSource(type) {
  const def = [...PRIMARY_SOURCES, ...MORE_SOURCES].find(s => s.type === type);
  if (!def) return;
  if (type === 'folder') {
    const path = await nativePickFolder('Absolute path of the folder to import.');
    if (!path) return;
    const recursive = await promptChoice({
      title: 'Folder recursion',
      message: 'Scan subfolders recursively?',
      choices: [{value: 'yes', label: 'Yes, recurse'}, {value: 'no', label: 'Top level only'}],
      defaultValue: 'yes',
    });
    pushSource({type: 'folder', id: path, path, label: def.label, recursive: recursive !== 'no'});
    return;
  }
  if (type === 'xbox360') {
    const path = await nativePickFolder('Absolute path of the Xbox 360 content folder.');
    if (!path) return;
    pushSource({type: 'xbox360', id: path, path, label: def.label});
    return;
  }
  if (type === 'arcade') {
    const path = await nativePickFolder('Absolute path of the arcade ROM folder.');
    if (!path) return;
    const setType = await promptChoice({
      title: 'Arcade set type',
      message: 'Choose the arcade set type.',
      choices: [{value: 'MAME', label: 'MAME'}, {value: 'FinalBurn Neo', label: 'FinalBurn Neo'}],
      defaultValue: 'MAME',
    });
    if (!setType) return;
    const dat = (await nativePickFile('Absolute DAT/XML path. Leave blank to use installed MAME metadata.')) ?? '';
    const command = (await promptInput({
      title: 'Launch command',
      message: 'Optional launch command. Use {rom_name} and {path}.',
      defaultValue: '',
    })) ?? '';
    pushSource({
      type: 'arcade', id: path, path, label: def.label,
      set_type: setType, dat_path: dat, command,
      adapter_id: setType === 'FinalBurn Neo' ? 'fbneo' : 'mame',
    });
    return;
  }
  if (['scummvm', 'rpcs3', 'vita3k'].includes(type)) {
    const path = await nativePickFolder(`Absolute path for ${def.label} import.`);
    if (!path) return;
    pushSource({type, id: path, path, label: def.label});
    return;
  }
  if (type === 'faugus') {
    pushSource({type: 'faugus', id: 'faugus', label: def.label});
    return;
  }
  pushSource({type, id: type, label: def.label});
}

async function applyEmulatorChoice(candidateId, value, choiceIndex = null) {
  const item = state.previewItems.find(row => row.candidate_id === candidateId);
  if (!item) return;
  if (!value) {
    state.emulatorChoices.delete(candidateId);
    return;
  }
  if (value === 'keep_custom') {
    state.emulatorChoices.set(candidateId, {emulator_id: null, adapter_id: null, launch_setup: 'keep_custom'});
  } else if (value === 'incomplete') {
    state.emulatorChoices.set(candidateId, {emulator_id: null, adapter_id: null, launch_setup: 'incomplete'});
  } else if (value === 'install_flatpak') {
    // FE-90: a chip names the choice it stands for; falling back to the first
    // Flatpak-capable one installed the wrong emulator when a candidate had two.
    const choices = item.emulator_choices || [];
    const choice = (Number.isInteger(choiceIndex) ? choices[choiceIndex] : null)
      || choices.find(c => c.flatpak_app_id);
    state.emulatorChoices.set(candidateId, {
      emulator_id: choice?.emulator_id ?? null,
      adapter_id: choice?.adapter_id ?? null,
      launch_setup: 'install_flatpak',
      flatpak_app_id: choice?.flatpak_app_id ?? null,
    });
    await installFlatpakIfNeeded(candidateId);
  } else if (value.startsWith('adapter:')) {
    const index = Number(value.split(':')[1]);
    const choice = (item.emulator_choices || [])[index];
    if (choice) {
      state.emulatorChoices.set(candidateId, {
        emulator_id: choice.emulator_id,
        adapter_id: choice.adapter_id,
        launch_setup: 'adapter',
      });
    }
  }
  // S38: both of these were unguarded awaits in a function whose callers
  // discarded its promise, so a 500 rejected into nothing. `emulatorChoices`
  // stayed out of sync with what the server had accepted, and the wizard went
  // on to commit a choice the user had effectively discarded -- or kept showing
  // a decision that had already been recorded. A failed commit must leave the
  // local choice visible and tell the user, not vanish.
  const action = state.decisions.get(candidateId)?.action || item.intended_action || 'import';
  // FE-90: `review` is a client-side holding state, not a server decision — the
  // endpoint answered 400 for it, so picking an emulator on an ambiguous row
  // rolled the choice back. Keep the choice and commit it once the user resolves
  // the ambiguity.
  if (action !== 'review') {
    try {
      await postDecisions([{
        candidate_id: candidateId,
        action,
        emulator_id: state.emulatorChoices.get(candidateId)?.emulator_id ?? null,
        adapter_id: state.emulatorChoices.get(candidateId)?.adapter_id ?? null,
        launch_setup: state.emulatorChoices.get(candidateId)?.launch_setup ?? null,
      }]);
    } catch (error) {
      state.emulatorChoices.delete(candidateId);
      notify('warning', t('notify.setup.emulator_choice_failed', {message: error.message}));
      renderPanel();
      return;
    }
  }
  try {
    const batch = selectedImportCandidates();
    // A candidate still under review is not part of the import yet, but its
    // readiness row should still answer the emulator the user just picked.
    if (!batch.includes(item)) batch.push(item);
    await runPreflightBatch(batch);
  } catch (error) {
    notify('warning', t('notify.setup.preflight_failed', {message: error.message}));
  }
  renderPanel();
}

async function installFlatpakIfNeeded(candidateId) {
  const choice = state.emulatorChoices.get(candidateId);
  if (!choice || choice.launch_setup !== 'install_flatpak' || !choice.flatpak_app_id) return;
  try {
    const result = await api('/api/emulators/install', {
      method: 'POST',
      body: JSON.stringify({app_id: choice.flatpak_app_id}),
    });
    if (result.job_id) {
      const job = await waitForJob(result.job_id);
      const failure = jobFailure(job);
      if (failure) throw new Error(failure);
    }
    // Only now is `install_flatpak` a claim about the machine rather than an
    // intention. S46: a failed install warned but left the flag in place, so
    // `postDecisions` committed `launch_setup:'install_flatpak'` for an emulator
    // that was never installed and every imported game came out not
    // launch-ready, with no way for the user to tell why.
    choice.launch_setup = 'installed';
  } catch (error) {
    notify('warning', t('notify.setup.flatpak_failed', {message: error.message}));
    // Clear the intent *and* the app id, so a later commit cannot re-assert it
    // and the candidate falls back to the wizard's other options.
    state.emulatorChoices.set(candidateId, { ...choice, launch_setup: null, flatpak_app_id: null });
    renderPanel();
  }
}

async function startPreviewScan() {
  if (!state.sources.length) throw new Error('Add at least one source before scanning.');
  state.busy = true;
  state.runningJobId = '';
  state.jobProgress = null;
  renderPanel();
  const payload = {
    sources: state.sources.map(source => {
      const copy = {...source};
      delete copy.label;
      delete copy._key;
      if (copy.type === 'folder') {
        copy.recursive = copy.recursive !== false;
      }
      return copy;
    }),
    options: {
      include_owned_uninstalled: state.options.include_owned_uninstalled,
    },
  };
  const accepted = await api('/api/v2/setup/preview', {method: 'POST', body: JSON.stringify(payload)});
  state.previewId = accepted.preview_id;
  state.revision = accepted.revision;
  state.runningJobId = accepted.job_id || '';
  if (accepted.job_id) {
    const job = await waitForJob(accepted.job_id, {
      onProgress: entry => {
        state.jobProgress = entry;
        updateSetupLiveStatus();
      },
    });
    const failure = jobFailure(job);
    if (failure) {
      state.busy = false;
      state.runningJobId = '';
      state.jobProgress = null;
      throw new Error(failure);
    }
  }
  await loadPreviewDocument();
  await loadPreviewItems();
  state.busy = false;
  state.runningJobId = '';
  state.jobProgress = null;
}

async function saveDecisions() {
  const batches = [];
  for (let i = 0; i < state.previewItems.length; i += 200) {
    batches.push(state.previewItems.slice(i, i + 200));
  }
  for (const batch of batches) await postDecisions(decisionPayload(batch));
}

async function runReadinessStep({manual = false} = {}) {
  if (!state.previewId) return;
  if (!manual && !selectedImportCandidates().length) return;
  state.busy = true;
  renderPanel();
  try {
    await saveDecisions();
    await runPreflightBatch(selectedImportCandidates());
  } finally {
    state.busy = false;
    renderPanel();
  }
}

async function revalidatePreview() {
  state.busy = true;
  state.stale = false;
  renderPanel();
  try {
    const accepted = await api('/api/v2/setup/preview/revalidate', {
      method: 'POST',
      body: JSON.stringify({preview_id: state.previewId}),
    });
    if (accepted.job_id) {
      const job = await waitForJob(accepted.job_id);
      const failure = jobFailure(job);
      if (failure) throw new Error(failure);
    }
    await loadPreviewDocument();
    if (!state.previewDoc?.revalidated) throw new Error('Preview was not revalidated.');
  } catch (error) {
    if (String(error.message || '').includes('PREVIEW_STALE') || String(error.message || '').includes('PREVIEW_LIBRARY_CHANGED')) {
      state.stale = true;
      notify('warning', error.message);
    } else throw error;
  } finally {
    state.busy = false;
    renderPanel();
  }
}

async function commitPreview() {
  state.busy = true;
  state.jobProgress = null;
  renderPanel();
  try {
    await saveDecisions();
    const accepted = await api('/api/v2/setup/commit', {
      method: 'POST',
      body: JSON.stringify({
        preview_id: state.previewId,
        revision: state.revision,
        options: {
          watch_folders: state.options.watch_folders,
          replace_existing: state.options.replace_existing,
          region_preference: state.options.region_preference,
          download_limit: state.options.download_limit,
        },
        emulator_choices: emulatorChoicePayload(),
      }),
    });
    state.importBatchId = accepted.import_batch_id || '';
    if (accepted.job_id) {
      state.runningJobId = accepted.job_id;
      const job = await waitForJob(accepted.job_id, {
        onProgress: entry => {
          state.jobProgress = entry;
          updateSetupLiveStatus();
        },
      });
      const failure = jobFailure(job);
      if (failure) throw new Error(failure);
      state.commitCounts = job?.result || {};
    }
    await runFinishPipeline();
  } catch (error) {
    if (String(error.message || '').includes('PREVIEW_STALE') || String(error.message || '').includes('PREVIEW_LIBRARY_CHANGED')) {
      state.stale = true;
      notify('warning', error.message);
      state.step = 7;
    } else {
      notify('error', error.message);
    }
  } finally {
    state.busy = false;
    state.runningJobId = '';
    state.jobProgress = null;
    renderPanel();
  }
}

async function runFinishPipeline() {
  const finishCounts = {...(state.commitCounts || {})};
  if (state.options.metadata_sync) {
    try {
      const sync = await api('/api/metadata/sync', {method: 'POST', body: '{}'});
      if (sync.job_id) {
        const job = await waitForJob(sync.job_id);
        const failure = jobFailure(job);
        if (failure) throw new Error(failure);
      }
    } catch (error) {
      notify('warning', t('notify.setup.metadata_sync_failed', {message: error.message}));
    }
  }
  if (state.importBatchId) {
    try {
      // Persist the auto-scrape preferences through the owned v2 endpoint so
      // the settings handler's normalization stays untouched.
      await api('/api/v2/metadata/scrape-settings', {
        method: 'POST',
        body: JSON.stringify({
          scrape_after_import: state.options.scrape_after_import,
          scrape_screenscraper_enabled: state.options.scrape_screenscraper_enabled,
          scrape_igdb_enabled: state.options.scrape_igdb_enabled,
          scrape_steamgrid_enabled: state.options.scrape_steamgrid_enabled,
        }),
      });
    } catch (error) {
      notify('warning', t('notify.setup.autoscrape_save_failed', {message: error.message}));
    }
  }
  // One auto-scrape call queues exactly the match + media jobs; review
  // stays available for matches the automatic pass could not resolve.
  // Matching still runs when no media types are selected (match-only).
  if (state.importBatchId && state.options.scrape_after_import) {
    try {
      const scrape = await api('/api/v2/metadata/auto-scrape', {
        method: 'POST',
        body: JSON.stringify({
          import_batch_id: state.importBatchId,
          media_types: state.options.media_types,
          overwrite: state.options.replace_existing,
        }),
      });
      if (scrape.queued) {
        if (scrape.match_job_id) await waitForJob(scrape.match_job_id, {timeoutMs: 600000});
        if (scrape.media_job_id) await waitForJob(scrape.media_job_id, {timeoutMs: 600000});
        if (scrape.preview_id) {
          const doc = await api(`/api/v2/metadata/matches/preview?preview_id=${encodeURIComponent(scrape.preview_id)}`);
          finishCounts.unmatched = (doc.counts?.unmatched ?? 0) + (doc.counts?.exact_review ?? 0) + (doc.counts?.likely ?? 0) + (doc.counts?.possible ?? 0);
          if (finishCounts.unmatched > 0) {
            state._openMatchReview = true;
          }
        }
      }
    } catch (error) {
      notify('warning', t('notify.setup.autoscrape_failed', {message: error.message}));
    }
  }
  try {
    const summary = await api('/api/v2/setup/summary');
    state.summary = summary;
    await refresh();
    const imported = AppState.games.filter(game => game.import_batch_id === state.importBatchId);
    state.importedGameIds = imported.map(game => String(game.game_id || game.id)).filter(Boolean);
    if (state.importedGameIds.length) {
      const batch = await api('/api/v2/launch/preflight/batch', {
        method: 'POST',
        body: JSON.stringify({
          items: state.importedGameIds.map(game_id => ({game_id, candidate: null})),
          fail_on_blocked: false,
        }),
      });
      finishCounts.launch_ready = batch.totals?.ready ?? 0;
      finishCounts.warning = batch.totals?.warning ?? 0;
      finishCounts.failed = batch.totals?.blocked ?? 0;
    }
  } catch (error) {
    notify('warning', t('notify.setup.final_summary_failed', {message: error.message}));
  }
  state.finishCounts = finishCounts;
  try {
    AppState.appSettings = await api('/api/settings', {
      method: 'POST',
      body: JSON.stringify({ welcome_completed: true }),
    });
  } catch (error) {
    notify('warning', t('notify.setup.welcome_save_failed', {message: error.message}));
  }
  state.step = 8;
}

function viewImportedGames() {
  resetQuery();
  AppState.importBatchId = state.importBatchId || '';
  refresh();
  saveAndClose();
}

function nextVisibleId(id) {
  return visibleSteps().map(step => step.id).find(next => next > id) ?? 8;
}

async function continueStep() {
  if (state.busy) return;
  try {
    if (state.step === 1) {
      await loadSummary();
      state.step = Number(state.summary?.next_action?.step || 2);
    } else if (state.step === 2) {
      if (!state.sources.length) throw new Error('Select at least one source.');
      state.step = 3;
      await startPreviewScan();
    } else if (state.step === 3) {
      state.step = 4;
    } else if (state.step === 4) {
      await saveDecisions();
      state.step = nextVisibleId(4);
      await runReadinessStep();
    } else if (state.step === 5) {
      state.step = nextVisibleId(5);
    } else if (state.step === 6) {
      state.step = nextVisibleId(6);
    } else if (state.step === 7) {
      if (state.stale) {
        await revalidatePreview();
        return;
      }
      await revalidatePreview();
      if (state.stale) return;
      await commitPreview();
      if (state._openMatchReview) {
        openMatchReview({import_batch_id: state.importBatchId});
        state._openMatchReview = false;
      }
    } else if (state.step === 8) {
      saveAndClose();
      return;
    }
    renderPanel();
  } catch (error) {
    notify('error', error.message);
    state.busy = false;
    renderPanel();
  }
}

function goBack() {
  const ids = visibleSteps().map(step => step.id);
  const index = ids.indexOf(state.step);
  if (index > 0 && !state.busy) {
    state.step = ids[index - 1];
    renderPanel();
  }
}

export function setupDismissedPersisted() {
  try { return localStorage.getItem('openbox.setup.dismissed') === '1'; } catch { return false; }
}

export function markSetupDismissed() {
  AppState.setupDismissed = true;
  try { localStorage.setItem('openbox.setup.dismissed', '1'); } catch {}
}

function saveAndClose() {
  markSetupDismissed();
  const dialog = $('setupCenter');
  if (dialog?.open) dialog.close();
}

export async function openSetupCenter({step = 2, advanced = null} = {}) {
  ensureSetupShell();
  state.advanced = advanced === null ? step !== 2 : advanced;
  if (!visibleSteps().some(item => item.id === step)) step = 2;
  state.step = step;
  renderPanel();
  const dialog = $('setupCenter');
  if (dialog && !dialog.open) dialog.showModal();
  // Load the summary after the dialog is visible: every call site invokes
  // this without awaiting, and the wizard must open synchronously as it did
  // before the unified open path (ui-smoke pins this timing).
  if (!state.summary) {
    try { await loadSummary(); renderPanel(); } catch { /* offline overview */ }
  }
}

function initSetupCenter() {
  if (initialized) return;
  initialized = true;
  ensureSetupShell();
  subscribe(['job.progress', 'job.finished'], event => {
    let payload;
    try { payload = JSON.parse(event.data); } catch { return; }
    if (!payload?.job_id || payload.job_id !== state.runningJobId) return;
    state.jobProgress = { ...(state.jobProgress || {}), ...payload };
    if ($('setupLiveProgress')) updateSetupLiveStatus();
    else if (state.busy && (state.step === 3 || state.step === 7)) renderPanel();
  });
  const dialog = $('setupCenter');
  if (dialog) {
    dialog.addEventListener('cancel', () => { AppState.setupDismissed = true; });
    dialog.addEventListener('cancel', markSetupDismissed);
  }
  renderPanel();
}

queueMicrotask(() => { initSetupCenter(); });

export { SUMMARY_KEYS, STEPS, waitForJob, emulatorChoicePayload, decisionPayload };
