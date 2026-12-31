/* mastery.js — completionist dashboard. */
import { $, escapeHtml } from './util.js';
import { t } from './i18n.js';
import { AppState, api } from './state.js';

const STATES = ['never', 'played', 'beaten', 'completed', 'mastered'];
function stateLabels() {
  return {
    never: t('mastery.never'),
    played: t('mastery.played'),
    beaten: t('mastery.beaten'),
    completed: t('mastery.completed'),
    mastered: t('mastery.mastered'),
  };
}
const STATE_COLORS = {
  never: 'var(--mastery-never)',
  played: 'var(--mastery-played)',
  beaten: 'var(--mastery-beaten)',
  completed: 'var(--mastery-completed)',
  mastered: 'var(--mastery-mastered)',
};

let dialog;
// FE-120: the decade filter re-issues the request; a slow earlier response could
// paint over the filter the user is looking at.
let loadSeq = 0;

function openMastery() {
  if (!dialog) initDom();
  // FE-120: showModal() throws InvalidStateError on an already-open dialog, and
  // the palette/shortcut can re-open this while it is up.
  if (!dialog.open) dialog.showModal();
  loadMastery();
}

function initDom() {
  dialog = $('masteryDialog');
  $('closeMastery').onclick = () => dialog.close();
  $('masteryDecadeFilter').onchange = () => loadMastery();
}

async function loadMastery() {
  const body = $('masteryBody');
  const request = ++loadSeq;
  body.innerHTML = `<p data-i18n="common.loading">${t('common.loading')}</p>`;
  try {
    const data = await api('/api/v2/insights/mastery');
    if (request !== loadSeq) return;
    render(data);
  } catch (e) {
    if (request !== loadSeq) return;
    body.innerHTML = `<p class="description">${escapeHtml(e.message)}</p>`;
  }
}

function render(data) {
  const filter = $('masteryDecadeFilter').value;
  const labels = stateLabels();
  const useDecades = filter !== '';
  const rows = useDecades ? Object.entries(data.decades || {}).sort() : Object.entries(data.platforms || {}).sort();

  let html = '<div class="mastery-list">';
  let rendered = 0;
  for (const [name, stats] of rows) {
    if (useDecades && filter !== 'all' && name !== filter) continue;
    const total = stats.total || 0;
    if (!total) continue;
    rendered += 1;
    html += `<div class="mastery-row" data-name="${escapeHtml(name)}">`;
    html += `<div class="mastery-label">${escapeHtml(name)} <span class="mastery-count">(${total})</span></div>`;
    html += '<div class="mastery-bar">';
    for (const state of STATES) {
      const count = stats[state] || 0;
      const pct = (count / total) * 100;
      if (!count) continue;
      html += `<div class="mastery-segment" data-state="${state}" data-name="${escapeHtml(name)}" style="width:${pct.toFixed(2)}%; background:${STATE_COLORS[state]}" title="${labels[state]}: ${count}"></div>`;
    }
    html += '</div>';
    html += '<div class="mastery-ra">';
    if (stats.ra_tracked) {
      html += `${t('mastery.ra_progress')}: ${stats.ra_avg_progress}% (${stats.ra_mastered}/${stats.ra_tracked})`;
    }
    html += '</div></div>';
  }
  html += '</div>';
  // FE-120: a decade with no scored games rendered an empty <div> and the body
  // went blank. Say so instead.
  if (!rendered) html = `<p class="description" data-i18n="mastery.empty">${escapeHtml(t('mastery.empty'))}</p>`;

  $('masteryOverall').innerHTML = renderOverall(data.overall || {});
  $('masteryBody').innerHTML = html;

  // S52: this dispatched app:show-game with a null id and wrote
  // `AppState.platformFilter`, which is not an AppState key, so a click did
  // nothing. A platform row now filters the library to that platform, the same
  // way the sidebar and the Explorer facets do. Decade rows have no library
  // filter to land on, so they are not clickable rather than dead.
  if (useDecades || !rendered) return;
  $('masteryBody').querySelectorAll('.mastery-segment').forEach(seg => {
    seg.classList.add('is-clickable');
    seg.setAttribute('role', 'button');
    seg.tabIndex = 0;
    seg.onkeydown = event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); seg.click(); } };
    seg.onclick = () => {
      AppState.activeFilterPreset = '';
      AppState.activePlaylist = '';
      AppState.explorerRules = {};
      AppState.platform = seg.dataset.name;
      AppState.selectedId = null;
      dialog?.close();
      import('./library.js').then(library => library.render());
    };
  });
}

function renderOverall(stats) {
  const total = stats.total || 0;
  const labels = stateLabels();
  if (!total) return `<p data-i18n="mastery.empty">${t('mastery.empty')}</p>`;
  let html = `<div class="mastery-overall"><div class="mastery-bar">`;
  for (const state of STATES) {
    const count = stats[state] || 0;
    const pct = (count / total) * 100;
    if (!count) continue;
    html += `<div class="mastery-segment" style="width:${pct.toFixed(2)}%; background:${STATE_COLORS[state]}" title="${labels[state]}: ${count}"></div>`;
  }
  html += `</div><div class="mastery-ra">`;
  if (stats.ra_tracked) html += `${t('mastery.ra_progress')}: ${stats.ra_avg_progress}%`;
  html += '</div></div>';
  return html;
}

export { openMastery };
