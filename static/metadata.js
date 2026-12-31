import { $, escapeHtml, fact, HTTP_URL_RE, apiPath } from './util.js';
import { api, notify, AppState, token, gameIdOf } from './state.js';
import { refresh, renderDetails } from './library.js';
import { confirmAction, promptChoice, openDialog, closeDialog } from './dialogs.js';
import { t } from './i18n.js';
import { mountGameTrailCard } from './trail.js';
import { waitForJob } from './setup.js';

const MATCH_FIELDS = ['title', 'platform', 'year', 'developer', 'publisher', 'genre', 'esrb', 'description', 'media_categories'];
const REVIEW_CLASSES = ['exact_review', 'likely', 'possible', 'unmatched'];
const MAX_MATCH_DECISION_BATCH = 200;
const FIELD_ALLOW_OPTIONS = ['title', 'platform', 'year', 'developer', 'publisher', 'genre', 'esrb', 'description'];
const MEDIA_ALLOW_OPTIONS = [
  ['cover', 'metadataCover'], ['background', 'metadataBackground'], ['screenshots', 'metadataScreenshots'],
  ['box_back', 'metadataBoxBack'], ['box_spine', 'metadataBoxSpine'], ['box_3d', 'metadataBox3d'],
  ['clear_logo', 'metadataClearLogo'], ['fanart', 'metadataFanart'], ['banner', 'metadataBanner'],
  ['icon', 'metadataIcon'], ['title_screen', 'metadataTitleScreen'], ['cart_front', 'metadataCartFront'],
  ['cart_back', 'metadataCartBack'], ['disc', 'metadataDisc'], ['advertisement', 'metadataAdvertisement'],
  ['manual', 'metadataManual'],
];

const reviewState = {
  previewId: '',
  revision: 0,
  counts: null,
  undecidedCounts: null,
  decidedIds: new Set(),
  cancelled: false,
  items: [],
  nextCursor: null,
  classFilter: '',
  loading: false,
  // FE-95: ticket for in-flight page loads, so a slow response for the previous
  // class filter cannot paint over the one the user is looking at.
  loadGen: 0,
  mode: 'review',
  // S43: bumped by every openMatchReview and openMigrationImport, so a superseded
  // preview's poll cannot write its revision over the current one or steal focus.
  generation: 0,
};

class SupersededReview extends Error {}

function totalLibraryCount() {
  return Array.isArray(AppState.games) ? AppState.games.length : 0;
}

function updateMatchLibraryLabels() {
  const count = totalLibraryCount();
  const label = t('metadata.match_entire_library_count', {count});
  const searchBtn = $('autoMatchMetadata');
  if (searchBtn) searchBtn.textContent = label;
  const reviewStartBtn = $('matchReviewStartLibrary');
  if (reviewStartBtn) reviewStartBtn.textContent = label;
}

function undecidedCountFor(matchClass) {
  if (reviewState.undecidedCounts && reviewState.undecidedCounts[matchClass] != null) {
    return Math.max(0, Number(reviewState.undecidedCounts[matchClass]) || 0);
  }
  if (reviewState.counts && reviewState.counts[matchClass] != null) {
    const total = Number(reviewState.counts[matchClass]) || 0;
    const decidedInVisible = reviewState.items.filter(
      item => item.class === matchClass && (item.decision || reviewState.decidedIds.has(item.game_id)),
    ).length;
    return Math.max(0, total - decidedInVisible);
  }
  return 0;
}

function updateBulkAcceptButtons() {
  const pairs = [
    ['exact_review', 'matchReviewBulkExact'],
    ['likely', 'matchReviewBulkLikely'],
  ];
  for (const [matchClass, id] of pairs) {
    const button = $(id);
    if (!button) continue;
    const kind = matchClass.replace('_', ' ');
    const remaining = undecidedCountFor(matchClass);
    if (!reviewState.previewId) {
      button.textContent = t('metadata.match_bulk_accept_none', {kind});
      button.disabled = true;
    } else if (remaining <= 0) {
      button.textContent = t('metadata.match_bulk_accept_none', {kind});
      button.disabled = true;
    } else if (remaining <= MAX_MATCH_DECISION_BATCH) {
      button.textContent = t('metadata.match_bulk_accept_all', {count: remaining, kind});
      button.disabled = false;
    } else {
      button.textContent = t('metadata.match_bulk_accept_batch', {
        batch: MAX_MATCH_DECISION_BATCH,
        total: remaining,
        kind,
      });
      button.disabled = false;
    }
  }
}

function setMissingDbNotice(missing) {
  const box = $('matchReviewMissingDb');
  if (box) box.hidden = !missing;
}

function ensureMatchReviewHosts() {
  const dialog = $('metadataDialog');
  if (!dialog || dialog.dataset.matchReviewHosts) return;
  dialog.dataset.matchReviewHosts = '1';
  const title = $('metadataDialogTitle');
  if (title) title.textContent = 'Metadata';
  const searchForm = $('metadataSearchForm');
  if (!searchForm) return;
  const tabs = document.createElement('div');
  tabs.className = 'match-review-tabs wide';
  tabs.innerHTML = `
    <button type="button" class="match-review-tab active" data-metadata-tab="review">Match review</button>
    <button type="button" class="match-review-tab" data-metadata-tab="search">Search database</button>
  `;
  searchForm.parentNode.insertBefore(tabs, searchForm);
  searchForm.classList.add('metadata-search-panel');
  const reviewPanel = document.createElement('div');
  reviewPanel.id = 'metadataReviewPanel';
  reviewPanel.className = 'match-review-panel wide';
  reviewPanel.innerHTML = `
    <div class="detail-card" id="matchReviewStartBox">
      <p class="description" id="matchReviewPolicyNotice">${escapeHtml(t('metadata.match_policy_notice'))}</p>
      <div class="extras">
        <button type="button" class="primary" id="matchReviewStartLibrary">${escapeHtml(t('metadata.match_entire_library'))}</button>
      </div>
      <div id="matchReviewMissingDb" hidden>
        <p class="description" role="status">${escapeHtml(t('metadata.match_db_missing'))}</p>
        <div class="extras">
          <button type="button" class="icon-button" id="matchReviewDownloadDb">${escapeHtml(t('metadata.download_database'))}</button>
        </div>
      </div>
    </div>
    <div class="match-review-toolbar">
      <div class="match-review-counts" id="matchReviewCounts"></div>
      <div class="match-review-bulk">
        <button type="button" class="icon-button" id="matchReviewBulkExact">Accept exact review</button>
        <button type="button" class="icon-button" id="matchReviewBulkLikely">Accept likely</button>
        <button type="button" class="primary" id="matchReviewApply">Apply accepted</button>
      </div>
    </div>
    <div class="match-review-filters" id="matchReviewFilters"></div>
    <div class="match-review-apply-options" id="matchReviewApplyOptions">
      <p class="description">Apply uses fill-missing by default. Check fields or media below only when you intend to replace existing values.</p>
      <div class="match-review-allow-grid" id="matchReviewFieldAllow"></div>
      <label class="check"><input type="checkbox" id="matchReviewReplaceExisting"> Replace existing fields/media (creates safety backup first)</label>
    </div>
    <div class="match-review-list" id="matchReviewList"></div>
    <div class="match-review-pagination">
      <button type="button" class="icon-button" id="matchReviewLoadMore" hidden>Load more</button>
    </div>
  `;
  searchForm.parentNode.insertBefore(reviewPanel, searchForm);
  tabs.querySelectorAll('[data-metadata-tab]').forEach(button => {
    button.onclick = () => setMetadataTab(button.dataset.metadataTab);
  });
  $('matchReviewStartLibrary').onclick = () => startMatchEntireLibrary().catch(error => notify(error.message));
  $('matchReviewDownloadDb').onclick = () => {
    setMetadataTab('search');
    const syncBtn = $('syncMetadata');
    if (syncBtn) {
      syncBtn.scrollIntoView({block: 'nearest', behavior: 'auto'});
      syncBtn.focus();
    }
  };
  $('matchReviewBulkExact').onclick = () => bulkAcceptClass('exact_review').catch(error => notify(error.message));
  $('matchReviewBulkLikely').onclick = () => bulkAcceptClass('likely').catch(error => notify(error.message));
  $('matchReviewApply').onclick = () => applyMatchReview().catch(error => notify(error.message));
  $('matchReviewLoadMore').onclick = () => loadMatchItems({append: true}).catch(error => notify(error.message));
  const fieldAllow = $('matchReviewFieldAllow');
  fieldAllow.innerHTML = FIELD_ALLOW_OPTIONS.map(name => `<label class="check"><input type="checkbox" data-field-allow="${name}"> ${escapeHtml(name.replace('_', ' '))}</label>`).join('');
  updateMatchLibraryLabels();
  updateBulkAcceptButtons();
}

function setMetadataTab(mode) {
  reviewState.mode = mode;
  document.querySelectorAll('.match-review-tab').forEach(button => {
    button.classList.toggle('active', button.dataset.metadataTab === mode);
  });
  const reviewPanel = $('metadataReviewPanel');
  const searchPanel = $('metadataSearchForm');
  if (reviewPanel) reviewPanel.hidden = mode !== 'review';
  if (searchPanel) searchPanel.hidden = mode !== 'search';
}

function formatFieldValue(key, value) {
  if (value == null || value === '') return '—';
  if (key === 'media_categories') return Array.isArray(value) && value.length ? value.join(', ') : '—';
  return String(value);
}

function renderScore(score = {}) {
  const reasons = Array.isArray(score.reasons) ? score.reasons : [];
  return `<div class="match-review-score">
    <span>Title ${Math.round((score.title_similarity || 0) * 100)}%</span>
    <span>Tokens ${Math.round((score.token_overlap || 0) * 100)}%</span>
    <span>Platform ${score.platform_exact ? 'exact' : 'different'}</span>
    ${reasons.length ? `<ul class="match-review-reasons">${reasons.map(reason => `<li>${escapeHtml(reason)}</li>`).join('')}</ul>` : ''}
  </div>`;
}

function renderFieldCompare(key, current, proposed) {
  const cur = formatFieldValue(key, current?.[key]);
  const next = proposed ? formatFieldValue(key, proposed?.[key]) : '—';
  const label = key === 'media_categories' ? 'Media' : key.replace('_', ' ');
  return `<div class="match-review-field" data-field="${escapeHtml(key)}">
    <span class="match-review-field-label">${escapeHtml(label)}</span>
    <div class="match-review-field-values">
      <span class="match-review-current" data-current="${escapeHtml(key)}">${escapeHtml(cur)}</span>
      <span class="match-review-proposed" data-proposed="${escapeHtml(key)}">${escapeHtml(next)}</span>
    </div>
  </div>`;
}

function renderMatchRow(item) {
  const proposed = item.proposed;
  const fields = MATCH_FIELDS.map(key => renderFieldCompare(key, item.current, proposed)).join('');
  const alternatives = Array.isArray(item.alternatives) ? item.alternatives : [];
  return `<article class="match-review-row" data-game-id="${escapeHtml(item.game_id)}" data-class="${escapeHtml(item.class)}">
    <header class="match-review-row-head">
      <span class="match-review-class">${escapeHtml(item.class.replace('_', ' '))}</span>
      ${renderScore(item.score)}
    </header>
    <div class="match-review-compare">${fields}</div>
    <div class="match-review-actions">
      ${proposed ? `<button type="button" class="primary" data-match-action="accept" data-database-id="${escapeHtml(proposed.database_id)}">Accept</button>` : ''}
      ${alternatives.length ? `<button type="button" class="icon-button" data-match-action="choose">Choose other</button>` : ''}
      <button type="button" class="icon-button" data-match-action="skip">Skip</button>
      <button type="button" class="icon-button" data-match-action="never">Never this ID</button>
    </div>
  </article>`;
}

function renderMatchCounts(counts = {}) {
  const parts = [
    ['auto_applied', 'Auto-applied'],
    ['exact_review', 'Exact review'],
    ['likely', 'Likely'],
    ['possible', 'Possible'],
    ['unmatched', 'Unmatched'],
  ];
  if (Number(counts.pending || 0) > 0) parts.push(['pending', 'Pending']);
  return parts.map(([key, label]) => `<span class="match-review-count" data-count="${key}"><strong>${Number(counts[key] || 0)}</strong> ${label}</span>`).join('');
}

function renderClassFilters() {
  const box = $('matchReviewFilters');
  if (!box) return;
  box.innerHTML = ['', ...REVIEW_CLASSES].map(value => {
    const label = value ? value.replace('_', ' ') : 'All classes';
    const active = reviewState.classFilter === value ? ' active' : '';
    return `<button type="button" class="match-review-filter${active}" data-class-filter="${escapeHtml(value)}">${escapeHtml(label)}</button>`;
  }).join('');
  box.querySelectorAll('[data-class-filter]').forEach(button => {
    button.onclick = () => {
      const next = button.dataset.classFilter || '';
      if (next === reviewState.classFilter) return;
      reviewState.classFilter = next;
      // FE-95: `.active` was painted once, when the toolbar was built, so the
      // pressed class never moved off "All classes".
      box.querySelectorAll('[data-class-filter]').forEach(other => {
        other.classList.toggle('active', other === button);
      });
      loadMatchItems().catch(error => notify(error.message));
    };
  });
}

function bindMatchRowActions() {
  document.querySelectorAll('.match-review-row [data-match-action]').forEach(button => {
    button.onclick = async () => {
      const row = button.closest('.match-review-row');
      const gameId = row?.dataset.gameId;
      const action = button.dataset.matchAction;
      if (!gameId || !action) return;
      try {
        if (action === 'accept') {
          const decisionAction = row.dataset.class === 'possible' ? 'choose' : 'accept';
          await postDecisions([{game_id: gameId, action: decisionAction, database_id: button.dataset.databaseId || null}]);
        } else if (action === 'skip') {
          await postDecisions([{game_id: gameId, action: 'skip', database_id: null}]);
        } else if (action === 'never') {
          const ok = await confirmAction({
            title: 'Never this database ID',
            target: row.querySelector('[data-proposed="title"]')?.textContent?.trim() || gameId,
            consequence: 'This proposed database match will be rejected for this game in future previews.',
            confirmLabel: 'Never match',
          });
          if (!ok) return;
          await postDecisions([{game_id: gameId, action: 'never', database_id: null}]);
        } else if (action === 'choose') {
          const item = reviewState.items.find(entry => entry.game_id === gameId);
          const choices = (item?.alternatives || []).map(alt => ({
            value: alt.database_id,
            label: `${alt.title}${alt.platform ? ` · ${alt.platform}` : ''}`,
          }));
          const databaseId = await promptChoice({
            title: 'Choose database match',
            message: 'Select another candidate for this game.',
            label: 'Database match',
            choices,
          });
          if (!databaseId) return;
          await postDecisions([{game_id: gameId, action: 'choose', database_id: databaseId}]);
        }
        await refreshPreviewDocument();
        await loadMatchItems();
        notify(t('notify.metadata.decision_saved'));
      } catch (error) {
        notify(error.message);
      }
    };
  });
}

function renderMatchList() {
  const list = $('matchReviewList');
  if (!list) return;
  if (!reviewState.items.length) {
    list.innerHTML = '<p class="description">No matches in this queue. Unique exact title+platform matches were auto-applied during preview.</p>';
    return;
  }
  list.innerHTML = reviewState.items.map(renderMatchRow).join('');
  bindMatchRowActions();
}

async function refreshPreviewDocument() {
  if (!reviewState.previewId) return;
  const doc = await api(`/api/v2/metadata/matches/preview?preview_id=${encodeURIComponent(reviewState.previewId)}`);
  reviewState.revision = doc.revision;
  reviewState.counts = doc.counts || {};
  reviewState.undecidedCounts = doc.undecided_counts || null;
  reviewState.cancelled = Boolean(doc.cancelled || doc.state === 'cancelled');
  const countsBox = $('matchReviewCounts');
  if (countsBox) countsBox.innerHTML = renderMatchCounts(reviewState.counts);
  updateBulkAcceptButtons();
}

async function waitForPreviewReady(previewId, generation) {
  for (let attempt = 0; attempt < 120; attempt += 1) {
    const doc = await api(`/api/v2/metadata/matches/preview?preview_id=${encodeURIComponent(previewId)}`);
    if (generation !== reviewState.generation) throw new SupersededReview();
    reviewState.revision = doc.revision;
    reviewState.counts = doc.counts || {};
    reviewState.undecidedCounts = doc.undecided_counts || null;
    reviewState.cancelled = Boolean(doc.cancelled || doc.state === 'cancelled');
    if (doc.state === 'ready' || doc.state === 'cancelled') return doc;
    if (doc.state === 'expired') throw new Error('Match preview expired');
    $('metadataStatus').textContent = doc.state === 'running' ? 'Building match preview…' : 'Match preview queued…';
    await new Promise(resolve => setTimeout(resolve, 800));
  }
  throw new Error('Match preview timed out');
}

async function loadMatchItems({append = false} = {}) {
  if (!reviewState.previewId) return;
  // FE-95: fast clicks issued overlapping requests and the slower one won, and a
  // failed request left `loading` stuck true with no message on screen.
  const gen = ++reviewState.loadGen;
  reviewState.loading = true;
  try {
    const params = new URLSearchParams({
      preview_id: reviewState.previewId,
      limit: '50',
    });
    const requestCursor = append ? reviewState.nextCursor : null;
    if (requestCursor) params.set('cursor', requestCursor);
    if (reviewState.classFilter) params.set('class', reviewState.classFilter);
    const page = await api(`/api/v2/metadata/matches/items?${params}`);
    if (gen !== reviewState.loadGen) return;
    reviewState.revision = page.revision;
    reviewState.nextCursor = page.next_cursor || null;
    const items = Array.isArray(page.items) ? page.items : [];
    for (const item of items) {
      if (item?.decision && item.game_id) reviewState.decidedIds.add(item.game_id);
    }
    reviewState.items = append ? [...reviewState.items, ...items] : items;
    renderMatchList();
    updateBulkAcceptButtons();
    const more = $('matchReviewLoadMore');
    if (more) more.hidden = !reviewState.nextCursor;
  } finally {
    // FE-95: a rejected request used to leave `loading` stuck true forever.
    if (gen === reviewState.loadGen) reviewState.loading = false;
  }
}

async function postDecisions(items) {
  const payload = {preview_id: reviewState.previewId, items};
  if (Number.isInteger(reviewState.revision) && reviewState.revision > 0) {
    payload.revision = reviewState.revision;
  }
  const result = await api('/api/v2/metadata/matches/decisions', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  for (const entry of items) {
    if (entry?.game_id) reviewState.decidedIds.add(entry.game_id);
  }
  if (result?.revision != null) reviewState.revision = Number(result.revision);
  if (result?.undecided_counts) reviewState.undecidedCounts = result.undecided_counts;
  return result;
}

async function collectUndecidedAcceptBatch(matchClass) {
  const batch = [];
  const seen = new Set();
  let cursor = null;
  let pageRevision = null;
  for (let pageCount = 0; pageCount < 25 && batch.length < MAX_MATCH_DECISION_BATCH; pageCount += 1) {
    const params = new URLSearchParams({
      preview_id: reviewState.previewId,
      limit: String(MAX_MATCH_DECISION_BATCH),
      class: matchClass,
      undecided: '1',
    });
    if (cursor) params.set('cursor', cursor);
    const page = await api(`/api/v2/metadata/matches/items?${params}`);
    if (page?.revision != null) {
      if (pageRevision !== null && page.revision !== pageRevision) break;
      pageRevision = page.revision;
      reviewState.revision = page.revision;
    }
    const rows = Array.isArray(page.items) ? page.items : [];
    for (const item of rows) {
      if (batch.length >= MAX_MATCH_DECISION_BATCH) break;
      if (!item?.game_id || seen.has(item.game_id)) continue;
      if (item.class && item.class !== matchClass) continue;
      if (item.decision || reviewState.decidedIds.has(item.game_id)) continue;
      const databaseId = item.proposed?.database_id || null;
      if (!databaseId) continue;
      seen.add(item.game_id);
      batch.push({game_id: item.game_id, action: 'accept', database_id: databaseId});
    }
    if (!page.next_cursor || page.next_cursor === cursor) break;
    cursor = page.next_cursor;
  }
  return batch;
}

async function bulkAcceptClass(matchClass) {
  if (!reviewState.previewId) return;
  const kind = matchClass.replace('_', ' ');
  const items = await collectUndecidedAcceptBatch(matchClass);
  if (!items.length) {
    notify(t('notify.metadata.none_to_accept', {kind}));
    updateBulkAcceptButtons();
    return;
  }
  // S37: the decisions POST is atomic -- one stale game_id or revision rejects
  // the whole batch. Say that nothing was accepted and reload so the list is current.
  try {
    await postDecisions(items);
  } catch (error) {
    notify(t('notify.metadata.no_matches_accepted', {message: error.message}));
    await refreshPreviewDocument().catch(() => {});
    await loadMatchItems().catch(() => {});
    return;
  }
  await refreshPreviewDocument();
  await loadMatchItems();
  notify(t('notify.metadata.accepted', {count: items.length, kind}));
}

function collectApplyOptions() {
  const replaceExisting = Boolean($('matchReviewReplaceExisting')?.checked);
  const fieldAllow = [...document.querySelectorAll('[data-field-allow]:checked')].map(node => node.dataset.fieldAllow);
  return {
    replace_existing: replaceExisting,
    field_allow_list: fieldAllow.length ? fieldAllow : null,
  };
}

async function applyMatchReview() {
  if (!reviewState.previewId) return;
  const options = collectApplyOptions();
  if (options.replace_existing) {
    const ok = await confirmAction({
      title: 'Replace existing metadata',
      target: 'Accepted match decisions',
      consequence: 'Checked fields will overwrite existing library values.',
      retained: 'A safety backup is created before replacement begins.',
      recovery: 'Restore from library backups if needed.',
      confirmLabel: 'Replace with backup',
    });
    if (!ok) return;
    if (!options.field_allow_list?.length) {
      notify(t('notify.metadata.select_field'));
      return;
    }
  }
  await api('/api/v2/metadata/matches/apply', {
    method: 'POST',
    body: JSON.stringify({
      preview_id: reviewState.previewId,
      revision: reviewState.revision,
      game_ids: null,
      field_allow_list: options.field_allow_list,
      replace_existing: options.replace_existing,
    }),
  });
  notify(t('notify.metadata.apply_started'));
  await refresh();
}

function buildMatchPreviewRequestBody({import_batch_id: importBatchId = null, game_ids: gameIds = null, scope = null} = {}) {
  if (importBatchId) return {import_batch_id: importBatchId};
  if (Array.isArray(gameIds) && gameIds.length) return {game_ids: gameIds};
  return {scope: scope || 'library'};
}

async function startMatchEntireLibrary({scope = 'library', game_ids: gameIds = null, import_batch_id: importBatchId = null} = {}) {
  ensureMatchReviewHosts();
  updateMatchLibraryLabels();
  const status = await api('/api/v2/metadata/status');
  renderMetadataStatus(status);
  if (!status.ready) {
    setMissingDbNotice(true);
    if (!$('metadataDialog').open) openDialog($('metadataDialog'));
    setMetadataTab('review');
    $('matchReviewDownloadDb')?.focus();
    notify(t('metadata.match_db_missing'));
    return;
  }
  setMissingDbNotice(false);
  const count = Array.isArray(gameIds) && gameIds.length ? gameIds.length : totalLibraryCount();
  const ok = await confirmAction({
    title: t('metadata.match_confirm_title'),
    message: t('metadata.match_confirm_message', {count}),
    consequence: t('metadata.match_policy_notice'),
    confirmLabel: t('metadata.match_confirm_button', {count}),
  });
  if (!ok) return;
  await openMatchReview({scope, game_ids: gameIds, import_batch_id: importBatchId});
}

async function openMetadataTools(trigger = null) {
  ensureMatchReviewHosts();
  updateMatchLibraryLabels();
  const opener = trigger instanceof HTMLElement ? trigger : (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  if (!$('metadataDialog').open) openDialog($('metadataDialog'), opener);
  setMetadataTab('review');
  renderClassFilters();
  updateBulkAcceptButtons();
  try {
    const status = await api('/api/v2/metadata/status');
    renderMetadataStatus(status);
    setMissingDbNotice(!status.ready);
  } catch (error) {
    notify(error.message);
  }
}

function openMigrationImport(kind = 'launchbox', trigger = null) {
  ensureMatchReviewHosts();
  updateMatchLibraryLabels();
  // Cancel any in-flight Match Review poll and clear previous Match Review UI so it cannot obscure the form.
  reviewState.generation += 1;
  reviewState.previewId = '';
  reviewState.items = [];
  reviewState.nextCursor = null;
  reviewState.counts = null;
  reviewState.undecidedCounts = null;
  reviewState.decidedIds.clear();
  reviewState.cancelled = false;
  const reviewList = $('matchReviewList');
  if (reviewList) reviewList.innerHTML = '';
  const reviewCounts = $('matchReviewCounts');
  if (reviewCounts) reviewCounts.innerHTML = '';
  const more = $('matchReviewLoadMore');
  if (more) more.hidden = true;
  updateBulkAcceptButtons();

  const opener = trigger instanceof HTMLElement
    ? trigger
    : (document.activeElement instanceof HTMLElement ? document.activeElement : null);
  const dialog = $('metadataDialog');
  setMetadataTab('search');
  if (dialog && !dialog.open) openDialog(dialog, opener);

  const isEsde = String(kind).toLowerCase() === 'esde';
  const section = $(isEsde ? 'esdeImportSection' : 'launchboxMigrationSection')
    || $(isEsde ? 'esdeImportCard' : 'launchboxMigrationCard');
  const input = $(isEsde ? 'esdeXmlPath' : 'launchboxXmlPath');
  section?.scrollIntoView?.({block: 'start', behavior: 'auto'});
  input?.focus?.({preventScroll: true});
}

async function openMatchReview({preview_id: previewId = '', import_batch_id: importBatchId = null, game_ids: gameIds = null, scope = null, class_filter: classFilter = ''} = {}) {
  ensureMatchReviewHosts();
  updateMatchLibraryLabels();
  const generation = ++reviewState.generation;
  reviewState.classFilter = classFilter || '';
  reviewState.decidedIds.clear();
  reviewState.undecidedCounts = null;
  reviewState.cancelled = false;
  if (!$('metadataDialog').open) openDialog($('metadataDialog'));
  setMetadataTab('review');
  renderClassFilters();
  try {
    if (!previewId) {
      const body = buildMatchPreviewRequestBody({import_batch_id: importBatchId, game_ids: gameIds, scope});
      const queued = await api('/api/v2/metadata/matches/preview', {method: 'POST', body: JSON.stringify(body)});
      previewId = queued.preview_id;
    }
    if (generation !== reviewState.generation) return;
    reviewState.previewId = previewId;
    setMissingDbNotice(false);
    const doc = await waitForPreviewReady(previewId, generation);
    const countsBox = $('matchReviewCounts');
    if (countsBox) countsBox.innerHTML = renderMatchCounts(reviewState.counts);
    await loadMatchItems();
    updateBulkAcceptButtons();
    if (doc?.state === 'cancelled' || reviewState.cancelled) {
      $('metadataStatus').textContent = t('metadata.match_cancelled_notice', {
        committed: Number(reviewState.counts?.auto_applied || 0),
        pending: Number(reviewState.counts?.pending || 0),
      });
    } else {
      $('metadataStatus').textContent = t('metadata.match_policy_notice');
    }
  } catch (error) {
    if (error instanceof SupersededReview) return;
    notify(error.message);
  }
}

async function steamMetadata(id) { try { notify(t('notify.metadata.steam_downloading')); await api('/api/metadata/steam',{method:'POST',body:JSON.stringify({id,game_id:gameIdOf(id)})}); await refresh(); notify(t('notify.metadata.steam_updated')); } catch(error) { notify(error.message); } }
async function openMetadata(game) {
  ensureMatchReviewHosts();
  updateMatchLibraryLabels();
  AppState.metadataGameId = game.id;
  $('metadataQuery').value = game.name;
  $('metadataResults').innerHTML = '';
  metadataCandidateView = null;
  if ($('metadataProviderFilters')) $('metadataProviderFilters').innerHTML = '';
  if (!$('metadataDialog').open) openDialog($('metadataDialog'));
  setMetadataTab('search');
  refreshSteamgridProvider();
  try {
    const status = await api('/api/v2/metadata/status');
    renderMetadataStatus(status);
    if (status.ready) searchMetadata();
  } catch(error) { notify(error.message); }
}

// SteamGridDB (S4): artwork-only provider — hidden when the key is missing,
// the toggle is off, or a 401 disabled it for the session.
const STEAMGRID_KINDS = ['cover', 'background', 'clear_logo', 'icon', 'banner'];

async function refreshSteamgridProvider() {
  const buttons = [$('searchSteamgrid'), $('bulkSteamgrid')].filter(Boolean);
  if (!buttons.length) return;
  let available = false;
  try {
    const status = await api('/api/v2/steamgrid/status');
    available = Boolean(status.configured && status.enabled && !status.disabled);
  } catch (error) { available = false; }
  buttons.forEach(button => { button.hidden = !available; });
}

function mergeSteamgridResults(results) {
  const box = $('metadataResults');
  if (!box) return;
  box.querySelectorAll('[data-provider="steamgrid"]').forEach(node => node.remove());
  if (!results.length) {
    box.insertAdjacentHTML('beforeend', `<p class="description" data-provider="steamgrid">${escapeHtml(t('metadata.steamgrid_no_results'))}</p>`);
    return;
  }
  box.insertAdjacentHTML('beforeend', results.map(item => `<div class="metadata-result" data-provider="steamgrid"><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(t('metadata.steamgrid_provider'))}${item.year ? ` · ${escapeHtml(item.year)}` : ''}</small></div><div class="extras"><button type="button" class="icon-button" data-choose-sgdb="${Number(item.id) || ''}">${escapeHtml(t('metadata.choose_thumbnails'))}</button><button type="button" class="primary" data-apply-sgdb="${Number(item.id) || ''}">${escapeHtml(t('common.apply'))}</button></div></div>`).join(''));
  box.querySelectorAll('[data-choose-sgdb]').forEach(button => button.onclick = () => chooseSteamgridArt(button.dataset.chooseSgdb));
  box.querySelectorAll('[data-apply-sgdb]').forEach(button => button.onclick = async () => {
    const checked = STEAMGRID_KINDS.filter(kind => document.querySelector(`[data-metadata-media="${kind}"]:checked`) || $(`matchReviewMedia_${kind}`)?.checked);
    try {
      const res = await api('/api/v2/steamgrid/apply', {method:'POST', body:JSON.stringify({
        id: AppState.games.find(item => item.id === AppState.metadataGameId)?.game_id,
        steamgrid_id: Number(button.dataset.applySgdb),
        media: checked.length ? checked : STEAMGRID_KINDS,
        replace_existing: Boolean($('metadataOverwrite')?.checked),
      })});
      if (res?.job_id) await waitForJob(res.job_id);
      closeDialog($('metadataDialog'));
      await refresh();
      notify(t('metadata.steamgrid_applied'));
    } catch(error) { notify(error.message); }
  });
}
function renderMetadataStatus(status = {}) {
  const state = status?.job?.state || '';
  $('metadataStatus').textContent = status.ready ? 'Local database ready.' : state === 'downloading' ? 'Downloading and indexing the official database...' : state === 'error' ? status?.job?.error || 'Error' : 'Download the official metadata database before searching.';
  $('syncMetadata').disabled = state === 'downloading';
  const coverage = status.coverage;
  const coverageBox = $('metadataCoverage');
  const factsBox = $('metadataCoverageFacts');
  if (coverageBox) {
    if (status.ready && coverage && coverage.games) {
      const fields = [
        ['with_cover', 'Games with box front'],
        ['with_background', 'Games with background'],
        ['with_box_back', 'Games with box back'],
        ['with_cart_front', 'Games with cart front'],
        ['with_disc', 'Games with disc'],
        ['with_advertisement', 'Games with ads / flyers'],
        ['with_title_screen', 'Games with title screen'],
        ['with_clear_logo', 'Games with clear logo'],
        ['with_manual', 'Games with manual'],
      ];
      factsBox.innerHTML = `${fact('Games', coverage.games)}${fact('Database matched', coverage.matched_games)}${fact('Match ratio', coverage.matched_ratio == null ? '-' : `${Math.round(coverage.matched_ratio * 100)}%`)}${fields.filter(([key]) => coverage[key] != null).map(([key, label]) => fact(label, coverage[key])).join('')}`;
      coverageBox.style.display = '';
    } else {
      coverageBox.style.display = 'none';
    }
  }
}

let metadataCandidateView = null;

function candidateSourceKey(candidate) {
  return candidate?.plugin_id ? `plugin:${candidate.plugin_id}` : String(candidate?.source || candidate?.provider || '');
}

function candidateSourceLabel(candidate) {
  const source = String(candidate?.source_name || candidate?.source || candidate?.provider || candidate?.plugin_id || 'Provider');
  const names = { launchbox: 'LaunchBox', screenscraper: 'ScreenScraper', igdb: 'IGDB', steamgriddb: 'SteamGridDB' };
  return names[source] || source;
}

function renderMetadataCandidateRows() {
  const box = $('metadataResults');
  const view = metadataCandidateView;
  if (!box || !view) return;
  box.querySelectorAll('[data-provider="candidate"]').forEach(node => node.remove());
  const rows = view.candidates
    .map((candidate, index) => ({ candidate, index }))
    .filter(({ candidate }) => view.enabled.has(candidateSourceKey(candidate)));
  if (!rows.length) {
    if (view.candidates.length) box.insertAdjacentHTML('beforeend', '<p class="description" data-provider="candidate">No provider candidates are enabled.</p>');
    return;
  }
  box.insertAdjacentHTML('beforeend', rows.map(({ candidate, index }) => {
    const label = candidateSourceLabel(candidate);
    const facts = [candidate.platform, candidate.year].filter(Boolean).map(escapeHtml).join(' · ');
    return `<div class="metadata-result" data-provider="candidate"><div><strong>${escapeHtml(candidate.name || '')}</strong><small>${escapeHtml(label)}${facts ? ` · ${facts}` : ''}</small></div><div class="extras"><button type="button" class="primary" data-apply-candidate="${index}">Use</button></div></div>`;
  }).join(''));
  box.querySelectorAll('[data-apply-candidate]').forEach(button => button.onclick = async () => {
    const candidate = view.candidates[Number(button.dataset.applyCandidate)];
    const game = AppState.games.find(item => item.id === AppState.metadataGameId);
    if (!candidate || !game) return;
    try {
      await api('/api/v2/metadata/candidates/apply', { method: 'POST', body: JSON.stringify({
        game_id: game.game_id,
        candidate,
        overwrite: Boolean($('metadataOverwrite')?.checked),
      }) });
      closeDialog($('metadataDialog'));
      await refresh();
      notify(t('notify.metadata.candidate_applied'));
    } catch (error) { notify(error.message); }
  });
}

function renderMetadataProviderFilters() {
  const box = $('metadataProviderFilters');
  const view = metadataCandidateView;
  if (!box) return;
  if (!view || !view.candidates.length) {
    box.innerHTML = '';
    return;
  }
  const sources = [...new Map(view.candidates.map(candidate => [candidateSourceKey(candidate), candidateSourceLabel(candidate)])).entries()];
  box.innerHTML = sources.map(([key, label]) => `<label class="check"><input type="checkbox" data-metadata-provider="${escapeHtml(key)}" ${view.enabled.has(key) ? 'checked' : ''}> ${escapeHtml(label)}</label>`).join('');
  box.querySelectorAll('[data-metadata-provider]').forEach(input => input.onchange = () => {
    if (input.checked) view.enabled.add(input.dataset.metadataProvider);
    else view.enabled.delete(input.dataset.metadataProvider);
    renderMetadataCandidateRows();
  });
}

async function searchMetadata() {
  try {
    const result = await api(`/api/metadata/search?id=${AppState.metadataGameId}&q=${encodeURIComponent($('metadataQuery').value)}`);
    $('metadataResults').innerHTML = result.results.length ? result.results.map(item => `<div class="metadata-result"><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.platform)}${item.release_date ? ` · ${escapeHtml(item.release_date)}` : ''}${item.developer ? ` · ${escapeHtml(item.developer)}` : ''}</small></div><div class="extras"><button type="button" class="icon-button" data-choose-lb="${Number(item.database_id) || ''}">${escapeHtml(t('metadata.choose_thumbnails'))}</button><button type="button" class="primary" data-apply-metadata="${Number(item.database_id) || ''}">Use</button></div></div>`).join('') : '<p class="description">No matching games found.</p>';
    metadataCandidateView = {
      candidates: Array.isArray(result.candidates) ? result.candidates : [],
      enabled: new Set((result.candidates || []).map(candidateSourceKey)),
    };
    renderMetadataProviderFilters();
    renderMetadataCandidateRows();
    document.querySelectorAll('[data-apply-metadata]').forEach(button => button.onclick = () => applyMetadata(button.dataset.applyMetadata));
    document.querySelectorAll('[data-choose-lb]').forEach(button => button.onclick = () => chooseLaunchBoxArt(button.dataset.chooseLb));
  } catch(error) { notify(error.message); }
}
if ($('metadataSearchForm')) $('metadataSearchForm').onsubmit = event => { event.preventDefault(); searchMetadata(); };
$('syncMetadata').onclick = async () => {
  try {
    await api('/api/metadata/sync',{method:'POST',body:'{}'});
    renderMetadataStatus({ready:false,job:{state:'downloading'}});
    watchMetadata();
  } catch(error) { notify(error.message); }
};
$('autoMatchMetadata').onclick = async () => {
  try {
    $('autoMatchMetadata').disabled = true;
    await startMatchEntireLibrary({scope: 'library'});
  } catch(error) { notify(error.message); }
  finally { $('autoMatchMetadata').disabled = false; }
};
$('searchScreenscraper').onclick = async () => {
  const game = AppState.games.find(item => item.id === AppState.metadataGameId);
  try {
    const result = await api(`/api/v2/screenscraper/search?q=${encodeURIComponent($('metadataQuery').value)}&platform=${encodeURIComponent(game?.platform || '')}`);
    metadataCandidateView = null;
    $('metadataProviderFilters').innerHTML = '';
    $('metadataResults').innerHTML = result.results.length ? result.results.map(item => `<div class="metadata-result"><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.system_name || '')}${item.year ? ` · ${escapeHtml(item.year)}` : ''}</small></div><div class="extras"><button type="button" class="icon-button" data-choose-ss="${Number(item.id) || ''}">${escapeHtml(t('metadata.choose_thumbnails'))}</button><button type="button" class="primary" data-apply-ss="${Number(item.id) || ''}">Use</button></div></div>`).join('') : '<p class="description">No ScreenScraper matches found.</p>';
    document.querySelectorAll('[data-choose-ss]').forEach(button => button.onclick = () => chooseScreenscraperArt(button.dataset.chooseSs));
    document.querySelectorAll('[data-apply-ss]').forEach(button => button.onclick = async () => {
      try {
        await api('/api/v2/screenscraper/apply',{method:'POST',body:JSON.stringify({id:AppState.games.find(item => item.id === AppState.metadataGameId)?.game_id,scraper_id:Number(button.dataset.applySs),media:['cover','screenshots','fanart','clear_logo']})});
        closeDialog($('metadataDialog'));
        await refresh();
        notify(t('notify.metadata.screenscraper_applied'));
      } catch(error) { notify(error.message); }
    });
  } catch(error) { notify(error.message); }
};
$('hashMatchScreenscraper').onclick = async () => {
  const game = AppState.games.find(item => item.id === AppState.metadataGameId);
  if (!game) return notify(t('notify.metadata.open_game_first'));
  if (!game.path) return notify(t('notify.metadata.no_rom_to_hash'));
  try {
    // The apply route hashes the ROM and matches by hash server-side.
    await api('/api/v2/screenscraper/apply',{method:'POST',body:JSON.stringify({id:game.game_id,rom_path:game.path,fields:['description','year','genre','developer','publisher'],media:['cover','screenshots','clear_logo']})});
    closeDialog($('metadataDialog'));
    notify(t('notify.metadata.screenscraper_hash_queued'));
  } catch(error) { notify(error.message); }
};
if ($('searchSteamgrid')) $('searchSteamgrid').onclick = async () => {
  try {
    const result = await api(`/api/v2/steamgrid/search?q=${encodeURIComponent($('metadataQuery').value)}`);
    metadataCandidateView = null;
    $('metadataProviderFilters').innerHTML = '';
    $('metadataResults').innerHTML = '';
    mergeSteamgridResults(result.results || []);
  } catch(error) { notify(error.message); }
};
if ($('bulkSteamgrid')) $('bulkSteamgrid').onclick = async () => {
  try {
    await api('/api/v2/steamgrid/match', {method:'POST', body:'{}'});
    notify(t('metadata.steamgrid_queued'));
  } catch(error) { notify(error.message); }
};
$('searchIgdb').onclick = async () => {
  const game = AppState.games.find(item => item.id === AppState.metadataGameId);
  try {
    const result = await api(`/api/metadata/igdb/search?q=${encodeURIComponent($('metadataQuery').value)}&platform=${encodeURIComponent(game?.platform || '')}`);
    metadataCandidateView = null;
    $('metadataProviderFilters').innerHTML = '';
    $('metadataResults').innerHTML = result.results.length ? result.results.map(item => `<div class="metadata-result"><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.platforms || '')}${item.year ? ` · ${escapeHtml(item.year)}` : ''}</small><p class="description">${escapeHtml(item.summary || '')}</p></div><button type="button" class="primary" data-apply-igdb="${Number(item.id) || ''}">Use</button></div>`).join('') : '<p class="description">No IGDB matches found.</p>';
    document.querySelectorAll('[data-apply-igdb]').forEach(button => button.onclick = async () => {
      try {
        await api('/api/metadata/igdb/apply',{method:'POST',body:JSON.stringify({id:AppState.metadataGameId,game_id:gameIdOf(AppState.metadataGameId),igdb_id:Number(button.dataset.applyIgdb)})});
        closeDialog($('metadataDialog'));
        await refresh();
        notify(t('notify.metadata.igdb_applied'));
      } catch(error) { notify(error.message); }
    });
  } catch(error) { notify(error.message); }
};
function checkedMediaKinds() {
  return MEDIA_ALLOW_OPTIONS.filter(([,id]) => $(id)?.checked).map(([name]) => name);
}

async function applyMetadata(databaseId) {
  const media = checkedMediaKinds();
  try {
    notify(t('notify.metadata.downloading_selected'));
    const result = await api('/api/metadata/apply',{method:'POST',body:JSON.stringify({id:AppState.metadataGameId,game_id:gameIdOf(AppState.metadataGameId),database_id:databaseId,media,overwrite:$('metadataOverwrite').checked})});
    closeDialog($('metadataDialog'));
    await refresh();
    notify((result.notes || []).length ? result.notes.join(' · ') : 'Metadata applied');
  } catch(error) { notify(error.message); }
}

// FE-135: the picker writes `data-kind` because that is what onPick() forwards to
// the apply endpoint, so it has to be the same fallback the grouping used -- a
// candidate that only carries `type` (the SteamGrid and ScreenScraper payloads
// do) was rendered with an empty kind and applied nothing. The thumbnail gets the
// same http(s)-only gate as the full URL: both end up in `img src`.
function thumbUrl(item) {
  const thumb = String(item.thumb || '');
  if (HTTP_URL_RE.test(thumb)) return thumb;
  return String(item.url || '');
}

// Thumbnail chooser (Flagship 2): shows every image candidate grouped by
// media kind and applies the exact thumbnail the user picks instead of the
// top pick. Reuses the dialog, grid, and button classes already in app.css.
async function openArtworkChooser({title, candidates, onPick}) {
  let dialog = $('artworkChooser');
  if (!dialog) {
    dialog = document.createElement('dialog');
    dialog.id = 'artworkChooser';
    dialog.setAttribute('aria-label', title);
    document.body.appendChild(dialog);
  }
  const groups = new Map();
  for (const item of candidates || []) {
    // Provider URLs become `media_urls` the server fetches; same http(s)-only
    // rule fact() applies to provider links.
    if (!HTTP_URL_RE.test(String(item.url || ''))) continue;
    const kind = item.kind || item.type || 'other';
    if (!groups.has(kind)) groups.set(kind, []);
    groups.get(kind).push(item);
  }
  dialog.innerHTML = `
    <div class="dialog-head"><h2>${escapeHtml(title)}</h2><button type="button" class="icon-button" id="artworkChooserClose" aria-label="${escapeHtml(t('common.close'))}">×</button></div>
    <p class="description">${escapeHtml(t('metadata.artwork_chooser_hint'))}</p>
    <div class="metadata-results">${[...groups.entries()].map(([kind, items]) => `
      <div class="wide section-title">${escapeHtml(kind.replace(/_/g, ' '))}</div>
      <div class="wide screenshot-grid">${items.map(item => `
        <button type="button" data-kind="${escapeHtml(item.kind || item.type || 'other')}" data-url="${escapeHtml(item.url || '')}" title="${escapeHtml([item.type, item.style, item.region].filter(Boolean).join(' · ') || kind)}">
          <img src="${escapeHtml(thumbUrl(item))}" alt="${escapeHtml(kind)}" loading="lazy">
        </button>`).join('')}</div>`).join('') || `<p class="description">${escapeHtml(t('metadata.artwork_chooser_empty'))}</p>`}</div>`;
  $('artworkChooserClose').onclick = () => closeDialog(dialog);
  dialog.querySelectorAll('.screenshot-grid button').forEach(button => {
    button.onclick = async () => {
      closeDialog(dialog);
      try {
        await onPick(button.dataset.kind, button.dataset.url);
      } catch(error) { notify(error.message); }
    };
  });
  openDialog(dialog);
}

async function applyExactLaunchBoxArt(databaseId, kind, url) {
  if (!kind || !url) return;
  const media = checkedMediaKinds();
  if (!media.includes(kind)) media.push(kind);
  notify(t('metadata.artwork_applying'));
  await api('/api/metadata/apply', {method:'POST', body:JSON.stringify({
    id: AppState.metadataGameId, game_id: gameIdOf(AppState.metadataGameId), database_id: Number(databaseId),
    media, media_urls: {[kind]: url}, overwrite: $('metadataOverwrite').checked,
  })});
  await refresh();
  notify(t('metadata.artwork_applied'));
}

async function applyExactSteamgridArt(steamgridId, kind, url) {
  if (!kind || !url) return;
  notify(t('metadata.artwork_applying'));
  const res = await api('/api/v2/steamgrid/apply', {method:'POST', body:JSON.stringify({
    id: AppState.games.find(item => item.id === AppState.metadataGameId)?.game_id,
    steamgrid_id: Number(steamgridId), media: [kind], media_urls: {[kind]: url}, replace_existing: true,
  })});
  if (res?.job_id) await waitForJob(res.job_id);
  await refresh();
  notify(t('metadata.artwork_applied'));
}

async function applyExactScreenscraperArt(scraperId, kind, url) {
  if (!kind || !url) return;
  notify(t('metadata.artwork_applying'));
  const res = await api('/api/v2/screenscraper/apply', {method:'POST', body:JSON.stringify({
    id: AppState.games.find(item => item.id === AppState.metadataGameId)?.game_id,
    scraper_id: Number(scraperId), media: [kind], media_urls: {[kind]: url}, replace_existing: true,
    fields: ['description', 'year', 'genre', 'developer', 'publisher'],
  })});
  if (res?.job_id) await waitForJob(res.job_id);
  await refresh();
  notify(t('metadata.artwork_applied'));
}

async function chooseLaunchBoxArt(databaseId) {
  try {
    const result = await api(`/api/v2/metadata/media-candidates?database_id=${Number(databaseId) || ''}`);
    await openArtworkChooser({
      title: t('metadata.artwork_chooser_title'),
      candidates: result.candidates || [],
      onPick: (kind, url) => applyExactLaunchBoxArt(databaseId, kind, url),
    });
  } catch(error) { notify(error.message); }
}

async function chooseSteamgridArt(steamgridId) {
  try {
    const metadata = await api('/api/v2/steamgrid/info', {method:'POST', body:JSON.stringify({steamgrid_id: Number(steamgridId)})});
    await openArtworkChooser({
      title: `${t('metadata.artwork_chooser_title')} · ${metadata.name || ''}`,
      candidates: metadata.media || [],
      onPick: (kind, url) => applyExactSteamgridArt(steamgridId, kind, url),
    });
  } catch(error) { notify(error.message); }
}

async function chooseScreenscraperArt(scraperId) {
  try {
    const metadata = await api('/api/v2/screenscraper/info', {method:'POST', body:JSON.stringify({scraper_id: Number(scraperId)})});
    await openArtworkChooser({
      title: `${t('metadata.artwork_chooser_title')} · ${metadata.name || ''}`,
      candidates: metadata.media || [],
      onPick: (kind, url) => applyExactScreenscraperArt(scraperId, kind, url),
    });
  } catch(error) { notify(error.message); }
}
async function watchMatchMetadata() {
  try {
    if (reviewState.previewId) {
      await refreshPreviewDocument();
      await loadMatchItems();
      $('autoMatchMetadata').disabled = false;
      notify(t('notify.metadata.review_updated'));
      return;
    }
    const status = await api('/api/metadata/status');
    const job = status.match_job || status.job || {};
    if (job.state === 'running') {
      $('metadataStatus').textContent = `Auto-matching: ${job.matched || 0} matched so far.`;
      return setTimeout(watchMatchMetadata, 1200);
    }
    $('autoMatchMetadata').disabled = false;
    await refresh();
    renderMetadataStatus(status);
    notify(t('notify.metadata.auto_match_finished', {count: job.matched || 0}));
  } catch(error) { notify(error.message); $('autoMatchMetadata').disabled = false; }
}
async function watchMetadata() {
  try {
    const status = await api('/api/v2/metadata/status');
    renderMetadataStatus(status);
    if (status?.job?.state === 'downloading') return setTimeout(watchMetadata, 1500);
    if (status.ready) { notify(t('notify.metadata.database_ready')); searchMetadata(); }
  } catch(error) { notify(error.message); }
}
function _achievementItems(source) {
  if (!source || !Array.isArray(source.items)) return '';
  return source.items.slice(0, 500).map(item => {
    const title = item.title || item.id || 'Achievement';
    const icon = item.icon_url || (item.badge ? apiPath(`/api/ra/badge?name=${encodeURIComponent(item.badge)}&locked=${item.earned ? 0 : 1}&token=${encodeURIComponent(token)}`) : '');
    return `<div class="achievement">${icon ? `<img src="${escapeHtml(icon)}" alt="" loading="lazy" decoding="async">` : ''}<div><strong>${escapeHtml(title)}</strong><small>${escapeHtml(item.description || '')}</small></div><span>${item.points ? `${Number(item.points)} pts` : ''}${item.earned ? ' · earned' : ''}</span></div>`;
  }).join('');
}

function renderAchievementTabs(container, game, { raResult = null } = {}) {
  if (!container) return;
  const sources = { ...(game?.achievement_sources || {}) };
  if (raResult && Number(raResult.total) > 0) {
    sources.retroachievements = {
      id: 'retroachievements',
      name: 'RetroAchievements',
      earned: Number(raResult.earned) || 0,
      total: Number(raResult.total) || 0,
      progress_pct: Number(raResult.earned || 0) * 100 / Math.max(1, Number(raResult.total) || 1),
      mastered: Boolean(raResult.mastered),
      items: (raResult.achievements || []).map(item => ({ ...item, icon_url: '' })),
    };
  }
  const keys = Object.keys(sources).filter(key => Number(sources[key]?.total) > 0);
  if (!keys.length) {
    container.innerHTML = '<p class="description">No achievement source has data yet. Match a ROM or refresh Steam/plugin stats.</p>';
    return;
  }
  const active = keys.includes(container.dataset.achievementActive) ? container.dataset.achievementActive : keys[0];
  container.dataset.achievementActive = active;
  const source = sources[active];
  const tabs = keys.map(key => `<button type="button" class="icon-button${key === active ? ' primary' : ''}" data-achievement-tab="${escapeHtml(key)}">${escapeHtml(sources[key].name || key)} · ${sources[key].earned}/${sources[key].total}</button>`).join('');
  const corrected = source.manual ? ' · Corrected manually' : '';
  container.innerHTML = `<div class="extras">${tabs}</div><p class="description">${source.earned} of ${source.total} earned · ${Number(source.progress_pct || 0).toFixed(1)}%${source.mastered ? ' · mastered' : ''}${corrected}</p>${active === 'retroachievements' ? '<div id="achievementTrailMount"></div>' : ''}<div class="form-grid"><label class="field"><span>Earned</span><input type="number" min="0" max="10000" id="achievementOverrideEarned" value="${Number(source.earned) || 0}"></label><label class="field"><span>Total</span><input type="number" min="0" max="10000" id="achievementOverrideTotal" value="${Number(source.total) || 0}"></label></div><div class="extras">${active === 'retroachievements' ? '' : '<button type="button" class="icon-button" id="refreshAchievementSource">Refresh</button>'}<button type="button" class="icon-button" id="saveAchievementOverride">Correct manually</button>${source.manual ? '<button type="button" class="icon-button" id="clearAchievementOverride">Clear correction</button>' : ''}</div><div class="achievement-list">${_achievementItems(source)}</div>`;
  if (active === 'retroachievements' && game?.game_id) {
    mountGameTrailCard(container.querySelector('#achievementTrailMount'), game.game_id);
  }
  const refreshButton = container.querySelector('#refreshAchievementSource');
  if (refreshButton) refreshButton.onclick = async () => {
    try {
      await api('/api/v2/achievements/refresh', { method: 'POST', body: JSON.stringify({ game_id: game.game_id, source: active }) });
      await refresh();
      const updated = AppState.games.find(item => String(item.game_id) === String(game.game_id)) || game;
      renderAchievementTabs(container, updated, { raResult });
    } catch (error) { notify(error.message); }
  };
  container.querySelectorAll('[data-achievement-tab]').forEach(button => {
    button.onclick = () => {
      container.dataset.achievementActive = button.dataset.achievementTab;
      renderAchievementTabs(container, game, { raResult });
    };
  });
  container.querySelector('#saveAchievementOverride').onclick = async () => {
    try {
      await api('/api/v2/achievements/override', { method: 'POST', body: JSON.stringify({
        game_id: game.game_id,
        source: active,
        earned: Number(container.querySelector('#achievementOverrideEarned').value),
        total: Number(container.querySelector('#achievementOverrideTotal').value),
      }) });
      await refresh();
      renderDetails();
    } catch (error) { notify(error.message); }
  };
  const clear = container.querySelector('#clearAchievementOverride');
  if (clear) clear.onclick = async () => {
    try {
      await api('/api/v2/achievements/override', { method: 'POST', body: JSON.stringify({ game_id: game.game_id, source: active, clear: true }) });
      await refresh();
      renderDetails();
    } catch (error) { notify(error.message); }
  };
}

async function loadAchievements(id) {
  try {
    $('achievementContent').innerHTML = '<p class="description">Matching ROM and loading progress...</p>';
    const result = await api('/api/ra/game',{method:'POST',body:JSON.stringify({id,game_id:gameIdOf(id)})});
    await refresh();
    const game = AppState.games.find(item => String(item.game_id) === String(gameIdOf(id)));
    if ($('achievementContent')) renderAchievementTabs($('achievementContent'), game, { raResult: result });
  } catch(error) { notify(error.message); renderDetails(); }
}

ensureMatchReviewHosts();
queueMicrotask(() => {
  if ($('metadataButton')) $('metadataButton').onclick = () => openMetadataTools($('toolsButton'));
});

export { steamMetadata, openMetadata, openMatchReview, openMigrationImport, openMetadataTools, startMatchEntireLibrary, buildMatchPreviewRequestBody, renderMetadataStatus, searchMetadata, applyMetadata, watchMatchMetadata, watchMetadata, loadAchievements, renderAchievementTabs };
