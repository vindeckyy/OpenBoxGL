import { importedCount } from './pure.js';
import './setup.js';
import { $, escapeHtml } from './util.js';
import { api, notify, showToast, nativePickFolder, nativePickFile, AppState } from './state.js';
import { refresh } from './library.js';
import { confirmAction, promptChoice, promptInput } from './dialogs.js';
import { t } from './i18n.js';

async function pickEmulatorForPlatform(platform, items) {
  if (!items?.length) return null;
  if (items.length === 1) return items[0].app_id;
  const choice = await promptChoice({
    title: `Emulators for ${platform}`,
    message: 'Choose an emulator to install, or cancel to skip this platform.',
    choices: items.map((item, index) => ({
      value: String(index),
      label: item.name || item.app_id || `Option ${index + 1}`,
    })),
    defaultValue: '0',
  });
  if (choice == null || choice === '') return null;
  const index = Number(choice);
  return items[index]?.app_id || null;
}

function reportImportOutcome(preview, result) {
  const added = importedCount(preview, result);
  const relinked = Number(result?.relinked ?? preview?.relinked ?? 0) || 0;
  const pending = result?.pending_relinks || preview?.pending_relinks || [];
  const ambiguous = result?.ambiguous_relinks || preview?.ambiguous_relinks || [];
  const reviewCount = pending.length + ambiguous.length;
  const installed = result?.installed?.length || 0;
  const parts = [`${added} games imported`];
  if (relinked > 0) parts.push(t('notify.imports.relinked_count', { count: relinked }));
  if (installed > 0) parts.push(`installed ${installed} emulator(s)`);
  if (reviewCount > 0) {
    parts.push(t('notify.imports.review_moved_count', { count: reviewCount }));
    showToast({
      level: 'warning',
      text: parts.join(' · '),
      action: t('notify.imports.review_moved_action'),
      ms: 10000,
      onAction: () => {
        document.dispatchEvent(new CustomEvent('app:open-import-review'));
      },
    });
    return;
  }
  notify(parts.join(' · '));
}

    async function importFolder() {
      const folder = await nativePickFolder('Enter the absolute path of the folder to import.');
      if (!folder) return;
      try {
        const preview = await api('/api/import',{method:'POST',body:JSON.stringify({folder,recommend:true})});
        const chosen = {};
        for (const [platform, items] of Object.entries(preview.recommendations || {})) {
          if (!items?.length) continue;
          const appId = await pickEmulatorForPlatform(platform, items);
          if (appId) chosen[platform] = appId;
        }
        const result = Object.keys(chosen).length
          ? await api('/api/import/wizard',{method:'POST',body:JSON.stringify({folder,chosen_emulators:chosen})})
          : preview;
        await refresh();
        reportImportOutcome(preview, result);
      } catch(error) { notify(error.message); }
    }
    async function importSteam() {
      try {
        const result = await api('/api/import/steam',{method:'POST',body:'{}'});
        await refresh();
        notify(`${result.added} Steam games imported · ${result.found} installed`);
      } catch(error) { notify(error.message); }
    }
    async function importHeroic() {
      try {
        const result = await api('/api/import/heroic',{method:'POST',body:'{}'});
        await refresh();
        notify(`${result.added} Heroic games imported · ${result.found} installed`);
      } catch(error) { notify(error.message); }
    }
    async function importEpic() {
      try {
        const result = await api('/api/import/epic',{method:'POST',body:'{}'});
        await refresh();
        notify(`${result.added} Epic games imported · ${result.found} installed`);
      } catch(error) { notify(error.message); }
    }
    async function importLutris() {
      try {
        const result = await api('/api/import/lutris',{method:'POST',body:'{}'});
        await refresh();
        notify(`${result.added} Lutris games imported · ${result.found} installed`);
      } catch(error) { notify(error.message); }
    }
    async function importWindowsStore(path, source) {
      try {
        const result = await api(path,{method:'POST',body:'{}'});
        await refresh();
        notify(t('notify.imports.store_result', {source, added: result.added, found: result.found}));
        if (result.errors?.length) notify(t('notify.imports.store_errors', {count: result.errors.length}));
      } catch(error) { notify(error.message); }
    }
    async function importGog() { return importWindowsStore('/api/v2/import/gog', 'GOG'); }
    async function importEa() { return importWindowsStore('/api/v2/import/ea', 'EA app'); }
    async function importUbisoft() { return importWindowsStore('/api/v2/import/ubisoft', 'Ubisoft Connect'); }
    async function importArcade() {
      const folder = await nativePickFolder('Absolute path of the arcade ROM folder');
      if (!folder) return;
      const source = await promptChoice({
        title: 'Arcade set type',
        message: 'Choose the arcade set type.',
        choices: [{value: 'MAME', label: 'MAME'}, {value: 'FinalBurn Neo', label: 'FinalBurn Neo'}],
        defaultValue: 'MAME',
      });
      if (!source) return;
      const dat = (await nativePickFile('Absolute DAT/XML path. Leave blank to use installed MAME metadata.')) ?? '';
      const command = (await promptInput({
        title: 'Launch command',
        message: 'Leave blank for the detected emulator. You can use {rom_name} and {path}.',
        defaultValue: '',
      })) ?? '';
      const players = await promptChoice({
        title: 'Player filter',
        message: 'Only import games supporting at least this many players.',
        choices: [{value: 'any', label: 'Any'}, {value: '2', label: '2+ players'}, {value: '4', label: '4+ players'}],
        defaultValue: 'any',
      });
      if (!players) return;
      const skipChd = await promptChoice({
        title: 'CHD filter',
        message: 'Skip games that need a CHD disc image?',
        choices: [{value: 'no', label: 'Include CHD games'}, {value: 'yes', label: 'Skip CHD games'}],
        defaultValue: 'no',
      });
      if (!skipChd) return;
      const skipInputsText = (await promptInput({
        title: 'Input filter',
        message: 'Skip games that need these controls. Comma-separated: trackball, lightgun, paddle, spinner, keyboard, mouse.',
        defaultValue: '',
      })) ?? '';
      const makePlaylists = await promptChoice({
        title: 'Generated playlists',
        message: 'Create Vertical and Requires CHD filter playlists from the imported metadata?',
        choices: [{value: 'no', label: 'No'}, {value: 'yes', label: 'Yes'}],
        defaultValue: 'yes',
      });
      if (!makePlaylists) return;
      try {
        const skipInputs = skipInputsText.split(',').map(item => item.trim()).filter(Boolean);
        const result = await api('/api/import/arcade',{method:'POST',body:JSON.stringify({folder,source,dat,command,players,skip_chd: skipChd === 'yes',skip_inputs:skipInputs,make_playlists: makePlaylists === 'yes'})});
        await refresh();
        notify(`${result.added} arcade games imported · ${result.found} matched`);
      } catch(error) { notify(error.message); }
    }
    async function importPico8() { return importLegacyFolder('/api/v2/import/pico8', 'PICO-8', 'PICO-8 carts folder'); }
    async function importMsu1() { return importLegacyFolder('/api/v2/import/msu1', 'MSU-1', 'SNES ROM folder containing .msu packs'); }
    async function importWhdload() { return importLegacyFolder('/api/v2/import/whdload', 'WHDLoad', 'Amiga WHDLoad folder'); }
    async function importLegacyFolder(path, label, prompt) {
      const folder = await nativePickFolder(prompt);
      if (!folder) return;
      try {
        const result = await api(path, {method: 'POST', body: JSON.stringify({folder})});
        await refresh();
        notify(`${result.added} ${label} games imported · ${result.found} found`);
        if (result.errors?.length) notify(`${label}: ${result.errors.length} folder entries skipped`);
      } catch(error) { notify(error.message); }
    }
    async function importDroppedFolder(folder) {
      try {
        const preview = await api('/api/import',{method:'POST',body:JSON.stringify({folder,recommend:true})});
        const chosen = {};
        for (const [platformName, items] of Object.entries(preview.recommendations || {})) {
          if (!items?.length) continue;
          const appId = await pickEmulatorForPlatform(platformName, items);
          if (appId) chosen[platformName] = appId;
        }
        const result = Object.keys(chosen).length
          ? await api('/api/import/wizard',{method:'POST',body:JSON.stringify({folder,chosen_emulators:chosen})})
          : preview;
        await refresh();
        reportImportOutcome(preview, result);
      } catch(error) { notify(error.message); }
    }
    async function runStartupStorefrontImports() {
      // Each source is attempted even if an earlier one fails. Failures used to
      // vanish; now they are named once, at the end.
      const settings = AppState.appSettings.storefront_auto_import || {};
      const enabled = value => typeof value === 'boolean' ? value : Boolean(value?.enabled);
      const optsBody = value => {
        if (!value || typeof value !== 'object') return '{}';
        const out = {};
        if (value.platform) out.platform = value.platform;
        if (value.include_uninstalled) out.include_uninstalled = true;
        return JSON.stringify(out);
      };
      const failed = [];
      let anyOk = false;
      const attempt = (label, request) => request.then(() => { anyOk = true; }).catch(() => { failed.push(label); });
      if (enabled(settings.steam)) await attempt('Steam', api('/api/import/steam',{method:'POST',body:optsBody(settings.steam)}));
      if (enabled(settings.heroic)) await attempt('Heroic', api('/api/import/heroic',{method:'POST',body:optsBody(settings.heroic)}));
      if (enabled(settings.epic)) await attempt('Epic', api('/api/import/epic',{method:'POST',body:optsBody(settings.epic)}));
      if (enabled(settings.lutris)) await attempt('Lutris', api('/api/import/lutris',{method:'POST',body:optsBody(settings.lutris)}));
      if (enabled(settings.gog)) await attempt('GOG', api('/api/import/gog',{method:'POST',body:optsBody(settings.gog)}));
      if (enabled(settings.ea)) await attempt('EA', api('/api/import/ea',{method:'POST',body:optsBody(settings.ea)}));
      if (enabled(settings.ubisoft)) await attempt('Ubisoft', api('/api/import/ubisoft',{method:'POST',body:optsBody(settings.ubisoft)}));
      if (enabled(settings.gameyfin)) {
        const gf = typeof settings.gameyfin === 'object' ? { ...settings.gameyfin, source: 'gameyfin' } : { source: 'gameyfin' };
        await attempt('Gameyfin', api('/api/storefront/import',{method:'POST',body:JSON.stringify(gf)}));
      }
      for (const [key, val] of Object.entries(settings)) {
        if (!key.startsWith('plugin:') || !enabled(val)) continue;
        const body = typeof val === 'object' ? { ...val, source: key } : { source: key };
        await attempt(key, api('/api/storefront/import',{method:'POST',body:JSON.stringify(body)}));
      }
      if (anyOk) await refresh();
      if (failed.length) notify(t('notify.imports.auto_failed', {sources: failed.join(', ')}));
    }

const IMPORT_PAGE_SIZE = 50;
const STALE_IMPORT_CODES = new Set(['LAUNCHBOX_STALE_PLAN', 'ESDE_STALE_PLAN', 'CONFLICT', 'PREVIEW_STALE']);

const launchBoxState = {
  preview: null,
  options: {},
  filter: 'all',
  page: 1,
  generation: 0,
  controller: null,
};

const esdeState = {
  preview: null,
  options: {},
  filter: 'all',
  page: 1,
  generation: 0,
  controller: null,
};

function isStaleImportError(error) {
  return Boolean(error && STALE_IMPORT_CODES.has(String(error.code || '')));
}

function buildImportReviewModel(report) {
  const plan = report?.plan || report || {};
  const counts = report?.counts || plan?.counts || report || {};
  const operations = Array.isArray(plan?.operations) ? plan.operations : [];
  const rawErrors = Array.isArray(plan?.errors)
    ? plan.errors
    : (Array.isArray(report?.errors) ? report.errors : []);
  const totalInXml = Number(counts.total_in_xml ?? counts.found ?? operations.length);
  const added = Number(counts.added ?? 0);
  const merged = Number(counts.merged ?? 0);
  const duplicates = Number(counts.duplicates ?? 0);
  const excluded = Number(counts.excluded ?? 0);
  // Duplicate rows are already counted inside `counts.skipped` in both Rust and Python;
  // compute non-duplicate skips separately so duplicates are never double-counted.
  const skippedTotal = Number(counts.skipped ?? 0);
  const otherSkipped = Math.max(0, skippedTotal - duplicates);
  const malformed = Number(counts.skipped_malformed ?? 0);
  const errorRows = rawErrors.map(message => ({action: 'error', message: String(message)}));
  if (malformed > rawErrors.length) {
    errorRows.push({
      action: 'error',
      message: t('metadata.import_malformed_summary', {count: malformed - rawErrors.length}),
    });
  }
  return {
    plan,
    counts: {
      totalInXml,
      added,
      merged,
      duplicates,
      excluded,
      skippedTotal,
      otherSkipped,
      malformed,
    },
    operations,
    errorRows,
    emulatorIds: Array.isArray(plan?.emulator_ids) ? plan.emulator_ids : (Array.isArray(report?.emulator_ids) ? report.emulator_ids : []),
    unsupportedFields: Array.isArray(plan?.unsupported_fields) ? plan.unsupported_fields : (Array.isArray(report?.unsupported_fields) ? report.unsupported_fields : []),
  };
}

function filterImportOperations(model, filter = 'all') {
  if (filter === 'error') return model.errorRows;
  if (filter === 'all') return model.operations;
  return model.operations.filter(operation => operation.action === filter);
}

function paginateImportRows(rows, page = 1, pageSize = IMPORT_PAGE_SIZE) {
  const list = Array.isArray(rows) ? rows : [];
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const safePage = Math.min(Math.max(1, Number(page) || 1), pages);
  const startIndex = (safePage - 1) * pageSize;
  const pageRows = list.slice(startIndex, startIndex + pageSize);
  return {
    page: safePage,
    pages,
    total,
    start: total ? startIndex + 1 : 0,
    end: startIndex + pageRows.length,
    rows: pageRows,
  };
}

function buildCompactApplyPayload(xmlPath, preview, options = {}) {
  const plan = preview?.plan || preview || {};
  const payload = {
    xml_path: xmlPath,
    options: options || {},
    preview_token: preview?.preview_token || plan?.preview_token || '',
    source_digest: preview?.source_digest || plan?.source_digest || '',
  };
  const stateRevision = preview?.state_revision || plan?.state_revision;
  if (stateRevision) payload.state_revision = stateRevision;
  return payload;
}

function invalidateLaunchBoxPreview({keepStatus = false} = {}) {
  launchBoxState.generation += 1;
  launchBoxState.controller?.abort();
  launchBoxState.controller = null;
  launchBoxState.preview = null;
  launchBoxState.options = {};
  launchBoxState.filter = 'all';
  launchBoxState.page = 1;
  const apply = $('applyLaunchBox');
  if (apply) { apply.hidden = true; apply.disabled = true; }
  const report = $('launchboxReport');
  if (report) { report.hidden = true; report.textContent = ''; }
  const status = $('launchboxStatus');
  if (status && !keepStatus) status.textContent = '';
}

function collectLaunchBoxOptions() {
  const sourceRoot = $('launchboxSourceRoot')?.value.trim() || '';
  const destinationRoot = $('launchboxDestinationRoot')?.value.trim() || '';
  if (Boolean(sourceRoot) !== Boolean(destinationRoot)) {
    throw new Error(t('metadata.launchbox_mapping_pair'));
  }
  const options = {};
  if (sourceRoot) options.path_mappings = [{source: sourceRoot, destination: destinationRoot}];
  const profileMap = {};
  const mappingText = $('launchboxEmulatorMap')?.value || '';
  for (const [index, line] of mappingText.split('\n').map(value => value.trim()).filter(Boolean).entries()) {
    const separator = line.indexOf('=');
    if (separator <= 0 || !line.slice(separator + 1).trim()) {
      throw new Error(t('metadata.launchbox_invalid_mapping', {line: index + 1}));
    }
    profileMap[line.slice(0, separator).trim()] = line.slice(separator + 1).trim();
  }
  if (Object.keys(profileMap).length) options.emulator_profile_map = profileMap;
  if ($('launchboxOverwrite')?.checked) options.overwrite_fields = true;
  return options;
}

function importActionLabel(action, format) {
  if (format === 'esde') {
    const keys = {
      add: 'metadata.esde_add', merge: 'metadata.esde_merge',
      skip: 'metadata.launchbox_skip', exclude: 'metadata.launchbox_exclude',
      error: 'metadata.esde_errors',
    };
    return t(keys[action] || 'metadata.esde_add');
  }
  const keys = {
    add: 'metadata.launchbox_add', merge: 'metadata.launchbox_merge',
    skip: 'metadata.launchbox_skip', exclude: 'metadata.launchbox_exclude',
    error: 'metadata.launchbox_errors',
  };
  return t(keys[action] || 'metadata.launchbox_skip');
}

function renderPaginatedImportReport({format, state, reportElement, statusElement, applyButton, restoreFocus = null}) {
  const report = state.preview;
  if (!reportElement || !statusElement || !report) return;
  const model = buildImportReviewModel(report);
  const {counts, operations, errorRows} = model;
  const prefix = format === 'esde' ? 'esde' : 'launchbox';

  const summaryParts = [
    t(`metadata.${prefix}_found`, {count: counts.totalInXml}),
    t(`metadata.${prefix}_add_count`, {count: counts.added}),
    t(`metadata.${prefix}_merge_count`, {count: counts.merged}),
  ];
  if (counts.duplicates > 0) summaryParts.push(t('metadata.import_duplicates_count', {count: counts.duplicates}));
  if (counts.otherSkipped > 0) summaryParts.push(t(`metadata.${prefix}_skip_count`, {count: counts.otherSkipped}));
  if (counts.excluded > 0) summaryParts.push(t('metadata.import_excluded_count', {count: counts.excluded}));
  if (counts.malformed > 0) summaryParts.push(t('metadata.import_malformed_count', {count: counts.malformed}));

  const warnings = [];
  if (model.emulatorIds.length) warnings.push(`${t('metadata.launchbox_emulators')}: ${model.emulatorIds.join(', ')}`);
  if (model.unsupportedFields.length) warnings.push(`${t('metadata.launchbox_unsupported')}: ${model.unsupportedFields.join(', ')}`);
  if (errorRows.length) {
    const sampleErrors = errorRows.slice(0, 5).map(row => row.message);
    warnings.push(`${t(`metadata.${prefix}_errors`)}: ${sampleErrors.join(' · ')}`);
  }

  const filterDefs = [
    ['all', 'metadata.import_filter_all', operations.length],
    ['add', 'metadata.import_filter_add', operations.filter(op => op.action === 'add').length],
    ['merge', 'metadata.import_filter_merge', operations.filter(op => op.action === 'merge').length],
    ['skip', 'metadata.import_filter_skip', operations.filter(op => op.action === 'skip').length],
    ['exclude', 'metadata.import_filter_exclude', operations.filter(op => op.action === 'exclude').length],
    ['error', 'metadata.import_filter_error', errorRows.length],
  ];

  const filtered = filterImportOperations(model, state.filter);
  const pageData = paginateImportRows(filtered, state.page, IMPORT_PAGE_SIZE);
  state.page = pageData.page;

  const filterBar = `<div class="match-review-filters" role="group" aria-label="${escapeHtml(t(`metadata.${prefix}_heading`))}">${filterDefs.map(([key, labelKey, count]) => `<button type="button" class="match-review-filter${state.filter === key ? ' active' : ''}" data-import-filter="${key}" aria-pressed="${state.filter === key}">${escapeHtml(t(labelKey, {total: count}))}</button>`).join('')}</div>`;

  const banner = `<p class="description" role="status">${escapeHtml(t('metadata.import_filter_banner', {
    total: operations.length,
    added: counts.added,
    merged: counts.merged,
    excluded: counts.excluded,
    duplicates: counts.duplicates,
  }))}</p>`;

  const rowsHtml = pageData.rows.map(operation => {
    if (operation.action === 'error') {
      return `<div class="detail-card" data-import-row="error"><strong>${escapeHtml(importActionLabel('error', format))}</strong> ${escapeHtml(operation.message)}</div>`;
    }
    const game = operation.game || {};
    const details = [];
    if (game.path) details.push(`${t('metadata.launchbox_path')}: ${game.path}`);
    if (operation.action === 'skip' && operation.reason === 'duplicate_source') {
      details.push(t('metadata.import_duplicate_reason'));
    } else if (operation.action === 'exclude') {
      details.push(t('metadata.import_excluded_reason'));
    } else if (operation.action === 'merge' && Object.keys(operation.changes || {}).length === 0) {
      details.push(t('metadata.import_unchanged'));
    }
    if (operation.review_fields?.length) {
      details.push(`${t(`metadata.${prefix}_review`)}: ${operation.review_fields.join(', ')}`);
    }
    const unnamedKey = format === 'esde' ? 'metadata.esde_unnamed' : 'metadata.launchbox_unnamed';
    return `<div class="detail-card" data-import-row="${escapeHtml(operation.action || 'skip')}"><strong>${escapeHtml(importActionLabel(operation.action, format))}</strong> ${escapeHtml(game.name || operation.source_id || t(unnamedKey))}${details.length ? `<p class="description">${escapeHtml(details.join(' · '))}</p>` : ''}</div>`;
  }).join('');

  const paginationBar = pageData.total > 0
    ? `<div class="match-review-pagination extras">
        <button type="button" class="icon-button" data-import-page="prev" ${pageData.page <= 1 ? 'disabled' : ''}>${escapeHtml(t('metadata.import_prev_page'))}</button>
        <span class="description" role="status" data-import-page-status>${escapeHtml(t('metadata.import_page_status', {
          page: pageData.page,
          pages: pageData.pages,
          start: pageData.start,
          end: pageData.end,
          total: pageData.total,
        }))}</span>
        <button type="button" class="icon-button" data-import-page="next" ${pageData.page >= pageData.pages ? 'disabled' : ''}>${escapeHtml(t('metadata.import_next_page'))}</button>
      </div>`
    : '';

  const emptyMessage = operations.length === 0 && errorRows.length === 0
    ? t(`metadata.${prefix}_no_operations`)
    : t('metadata.import_no_matching_filter');

  reportElement.innerHTML = `<div class="detail-card"><strong>${escapeHtml(summaryParts.join(' · '))}</strong>${warnings.length ? `<p class="description">${escapeHtml(warnings.join(' · '))}</p>` : ''}${banner}</div>${filterBar}${rowsHtml || `<p class="description">${escapeHtml(emptyMessage)}</p>`}${paginationBar}`;
  reportElement.hidden = false;

  reportElement.querySelectorAll('[data-import-filter]').forEach(button => {
    button.onclick = () => {
      const nextFilter = button.dataset.importFilter || 'all';
      state.filter = nextFilter;
      state.page = 1;
      renderPaginatedImportReport({
        format,
        state,
        reportElement,
        statusElement,
        applyButton,
        restoreFocus: {type: 'filter', value: nextFilter},
      });
    };
  });
  const prevBtn = reportElement.querySelector('[data-import-page="prev"]');
  if (prevBtn) prevBtn.onclick = () => {
    if (state.page > 1) {
      state.page -= 1;
      renderPaginatedImportReport({
        format,
        state,
        reportElement,
        statusElement,
        applyButton,
        restoreFocus: {type: 'page', value: 'prev'},
      });
    }
  };
  const nextBtn = reportElement.querySelector('[data-import-page="next"]');
  if (nextBtn) nextBtn.onclick = () => {
    if (state.page < pageData.pages) {
      state.page += 1;
      renderPaginatedImportReport({
        format,
        state,
        reportElement,
        statusElement,
        applyButton,
        restoreFocus: {type: 'page', value: 'next'},
      });
    }
  };

  if (restoreFocus) {
    let target = null;
    if (restoreFocus.type === 'filter') {
      target = Array.from(reportElement.querySelectorAll('[data-import-filter]'))
        .find(btn => (btn.dataset?.importFilter || '') === restoreFocus.value) || null;
    } else if (restoreFocus.type === 'page') {
      const primary = restoreFocus.value === 'prev' ? prevBtn : nextBtn;
      const fallback = restoreFocus.value === 'prev' ? nextBtn : prevBtn;
      if (primary && !primary.disabled) target = primary;
      else if (fallback && !fallback.disabled) target = fallback;
      else {
        target = Array.from(reportElement.querySelectorAll('[data-import-filter]'))
          .find(btn => btn.getAttribute?.('aria-pressed') === 'true') || null;
      }
    }
    target?.focus?.();
  }

  statusElement.textContent = t(`metadata.${prefix}_preview_ready`);
  if (applyButton) {
    const plan = report?.plan || report;
    const hasToken = Boolean(report?.preview_token || plan?.preview_token);
    const hasDigest = Boolean(report?.source_digest || plan?.source_digest);
    applyButton.hidden = false;
    applyButton.disabled = !hasToken || !hasDigest;
  }
}

function renderLaunchBoxReport(report) {
  launchBoxState.preview = report;
  launchBoxState.filter = 'all';
  launchBoxState.page = 1;
  renderPaginatedImportReport({
    format: 'launchbox',
    state: launchBoxState,
    reportElement: $('launchboxReport'),
    statusElement: $('launchboxStatus'),
    applyButton: $('applyLaunchBox'),
  });
}

async function previewLaunchBox() {
  const xmlPath = $('launchboxXmlPath')?.value.trim() || '';
  if (!xmlPath) return notify(t('metadata.launchbox_source_required'));
  const button = $('previewLaunchBox');
  let options;
  try {
    options = collectLaunchBoxOptions();
  } catch (error) {
    notify(error.message);
    return;
  }
  launchBoxState.controller?.abort();
  const controller = new AbortController();
  launchBoxState.controller = controller;
  const gen = ++launchBoxState.generation;
  try {
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    const report = await api('/api/v2/import/launchbox/preview', {
      method: 'POST',
      signal: controller.signal,
      body: JSON.stringify({xml_path: xmlPath, options}),
    });
    if (gen !== launchBoxState.generation) return;
    launchBoxState.options = options;
    renderLaunchBoxReport(report);
  } catch (error) {
    if (error?.name === 'AbortError' || gen !== launchBoxState.generation) return;
    invalidateLaunchBoxPreview();
    notify(error.message);
  } finally {
    if (gen === launchBoxState.generation) {
      launchBoxState.controller = null;
      if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
    }
  }
}

async function applyLaunchBox() {
  const xmlPath = $('launchboxXmlPath')?.value.trim() || '';
  const preview = launchBoxState.preview;
  if (!xmlPath || !preview?.preview_token || !preview?.source_digest) {
    return notify(t('metadata.launchbox_preview_required'));
  }
  const button = $('applyLaunchBox');
  const model = buildImportReviewModel(preview);
  const ok = await confirmAction({
    title: t('metadata.launchbox_confirm_title'),
    message: t('metadata.launchbox_confirm_message'),
    consequence: t('metadata.launchbox_confirm_consequence', {
      total: model.operations.length,
      added: model.counts.added,
      merged: model.counts.merged,
      excluded: model.counts.excluded,
      duplicates: model.counts.duplicates,
      malformed: model.counts.malformed,
    }),
    confirmLabel: t('metadata.launchbox_confirm_button'),
    destructive: true,
  });
  if (!ok) return;
  try {
    const options = collectLaunchBoxOptions();
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    const body = buildCompactApplyPayload(xmlPath, preview, options);
    const result = await api('/api/v2/import/launchbox/apply', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    invalidateLaunchBoxPreview({keepStatus: true});
    const status = $('launchboxStatus');
    if (status) status.textContent = t('metadata.launchbox_applied', {added: result.added ?? 0, merged: result.merged ?? 0});
    await refresh();
  } catch (error) {
    if (isStaleImportError(error)) {
      invalidateLaunchBoxPreview({keepStatus: true});
      const status = $('launchboxStatus');
      if (status) status.textContent = t('metadata.import_stale_conflict');
    }
    notify(error.message);
  } finally {
    if (button) { button.disabled = !launchBoxState.preview; button.removeAttribute('aria-busy'); }
  }
}

function bindLaunchBoxMigration() {
  const browse = $('browseLaunchBoxXml');
  if (browse) browse.onclick = async () => {
    const path = await nativePickFile(t('metadata.launchbox_select_file'));
    if (path) { $('launchboxXmlPath').value = path; invalidateLaunchBoxPreview(); }
  };
  const preview = $('previewLaunchBox');
  if (preview) preview.onclick = previewLaunchBox;
  const apply = $('applyLaunchBox');
  if (apply) apply.onclick = applyLaunchBox;
  for (const id of ['launchboxXmlPath', 'launchboxSourceRoot', 'launchboxDestinationRoot', 'launchboxEmulatorMap', 'launchboxOverwrite']) {
    const control = $(id);
    control?.addEventListener(control.type === 'checkbox' ? 'change' : 'input', () => invalidateLaunchBoxPreview());
  }
}

function invalidateEsdePreview({keepStatus = false} = {}) {
  esdeState.generation += 1;
  esdeState.controller?.abort();
  esdeState.controller = null;
  esdeState.preview = null;
  esdeState.options = {};
  esdeState.filter = 'all';
  esdeState.page = 1;
  const apply = $('applyEsde');
  if (apply) { apply.hidden = true; apply.disabled = true; }
  const report = $('esdeReport');
  if (report) { report.hidden = true; report.textContent = ''; }
  const status = $('esdeStatus');
  if (status && !keepStatus) status.textContent = '';
}

function renderEsdeReport(report) {
  esdeState.preview = report;
  esdeState.filter = 'all';
  esdeState.page = 1;
  renderPaginatedImportReport({
    format: 'esde',
    state: esdeState,
    reportElement: $('esdeReport'),
    statusElement: $('esdeStatus'),
    applyButton: $('applyEsde'),
  });
}

async function previewEsde() {
  const xmlPath = $('esdeXmlPath')?.value.trim() || '';
  if (!xmlPath) return notify(t('metadata.esde_source_required'));
  const button = $('previewEsde');
  esdeState.controller?.abort();
  const controller = new AbortController();
  esdeState.controller = controller;
  const gen = ++esdeState.generation;
  try {
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    const report = await api('/api/v2/import/esde/preview', {
      method: 'POST',
      signal: controller.signal,
      body: JSON.stringify({xml_path: xmlPath, options: {}}),
    });
    if (gen !== esdeState.generation) return;
    esdeState.options = {};
    renderEsdeReport(report);
  } catch (error) {
    if (error?.name === 'AbortError' || gen !== esdeState.generation) return;
    invalidateEsdePreview();
    notify(error.message);
  } finally {
    if (gen === esdeState.generation) {
      esdeState.controller = null;
      if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
    }
  }
}

async function applyEsde() {
  const xmlPath = $('esdeXmlPath')?.value.trim() || '';
  const preview = esdeState.preview;
  if (!xmlPath || !preview?.preview_token || !preview?.source_digest) {
    return notify(t('metadata.esde_preview_required'));
  }
  const button = $('applyEsde');
  const model = buildImportReviewModel(preview);
  const ok = await confirmAction({
    title: t('metadata.esde_confirm_title'),
    message: t('metadata.esde_confirm_message'),
    consequence: t('metadata.esde_confirm_consequence', {
      total: model.operations.length,
      added: model.counts.added,
      merged: model.counts.merged,
      excluded: model.counts.excluded,
      duplicates: model.counts.duplicates,
      malformed: model.counts.malformed,
    }),
    confirmLabel: t('metadata.esde_confirm_button'),
    destructive: true,
  });
  if (!ok) return;
  try {
    if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
    const body = buildCompactApplyPayload(xmlPath, preview, esdeState.options || {});
    const result = await api('/api/v2/import/esde/apply', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    invalidateEsdePreview({keepStatus: true});
    const status = $('esdeStatus');
    if (status) status.textContent = t('metadata.esde_applied', {added: result.added ?? result.counts?.added ?? 0, merged: result.merged ?? result.counts?.merged ?? 0});
    await refresh();
  } catch (error) {
    if (isStaleImportError(error)) {
      invalidateEsdePreview({keepStatus: true});
      const status = $('esdeStatus');
      if (status) status.textContent = t('metadata.import_stale_conflict');
    }
    notify(error.message);
  } finally {
    if (button) { button.disabled = !esdeState.preview; button.removeAttribute('aria-busy'); }
  }
}

function bindEsdeImport() {
  const browse = $('browseEsdeXml');
  if (browse) browse.onclick = async () => {
    const path = await nativePickFile(t('metadata.esde_select_file'));
    if (path) { $('esdeXmlPath').value = path; invalidateEsdePreview(); }
  };
  if ($('previewEsde')) $('previewEsde').onclick = previewEsde;
  if ($('applyEsde')) $('applyEsde').onclick = applyEsde;
  $('esdeXmlPath')?.addEventListener('input', () => invalidateEsdePreview());
}

export { importFolder, importSteam, importHeroic, importEpic, importLutris, importGog, importEa, importUbisoft, importArcade, importPico8, importMsu1, importWhdload, importDroppedFolder, runStartupStorefrontImports, bindLaunchBoxMigration, bindEsdeImport, buildImportReviewModel, filterImportOperations, paginateImportRows, buildCompactApplyPayload };
