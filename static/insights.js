/* Play Insights — 1.7.1, wired in 1.8.0
   Renders GitHub-like heatmap + streak + top platforms/genres/games into #insightsPanel.
   Uses app.css tokens only. No deps. Lazy-loads via /api/v2/insights/summary when
   the panel first scrolls into view; reloads on app:state-refreshed while visible.
   Table fallback for a11y.
*/
import { formatHours, formatMoney } from './pure.js';
import { $, escapeHtml } from './util.js';
import { api, AppState, notify } from './state.js';
import { t } from './i18n.js';
import { openWrapped } from './wrapped.js';
import { mountPlayerLog } from './playerlog.js';
import { mountTrailShelf } from './trail.js';
import { mountItineraryWidget, openItineraryDialog } from './itinerary.js';
import { refresh } from './library.js';

const LEVEL_CLASS = ['level-0', 'level-1', 'level-2', 'level-3', 'level-4'];
const RANGE_KEY = 'openbox-insights-range';
const COLLAPSE_KEY = 'openbox-insights-collapsed';
const REFRESH_DEBOUNCE_MS = 2000;

let rangeDays = 365;
let refreshTimer = 0;
// FE-111: a range switch re-issued every request; the slowest response painted
// last, so 30 days occasionally rendered 365 days' numbers.
let loadSeq = 0;
let observer = null;
let loaded = false;
let collapsed = false;

function storedCollapsed() {
  try {
    return localStorage.getItem(COLLAPSE_KEY) === '1';
  } catch { /* storage unavailable */ }
  return false;
}

function storedRange() {
  try {
    const value = Number(localStorage.getItem(RANGE_KEY));
    if ([30, 90, 365].includes(value)) return value;
  } catch { /* storage unavailable */ }
  return 365;
}

function renderHeatmap(heatmap) {
  const cells = heatmap.map(cell => {
    const cls = LEVEL_CLASS[Math.max(0, Math.min(4, cell.level || 0))] || 'level-0';
    const title = `${cell.date}: ${cell.count} session${cell.count === 1 ? '' : 's'} • ${formatHours(cell.seconds)}`;
    return `<div class="insight-cell ${cls}" data-date="${escapeHtml(cell.date)}" role="gridcell" aria-label="${escapeHtml(title)}" title="${escapeHtml(title)}"></div>`;
  }).join('');
  const tableRows = heatmap.map(cell => `<tr><td>${escapeHtml(cell.date)}</td><td>${cell.count}</td><td>${escapeHtml(formatHours(cell.seconds))}</td><td>${cell.level}</td></tr>`).join('');
  const label = t('insights.heatmap_label', { days: rangeDays });
  return `
    <div class="insight-heatmap" role="grid" aria-label="${escapeHtml(label)}">${cells}</div>
    <table class="insight-heatmap-table sr-only" aria-label="${escapeHtml(label)}">
      <thead><tr><th>${escapeHtml(t('insights.col_date'))}</th><th>${escapeHtml(t('insights.col_sessions'))}</th><th>${escapeHtml(t('insights.col_playtime'))}</th><th>${escapeHtml(t('insights.col_level'))}</th></tr></thead>
      <tbody>${tableRows}</tbody>
    </table>
  `;
}

function renderTotals(totals) {
  return `
    <div class="insight-cards">
      <div class="insight-card"><div class="insight-card-value">${totals.games}</div><div class="insight-card-label">${escapeHtml(t('insights.games'))}</div></div>
      <div class="insight-card"><div class="insight-card-value">${totals.played}</div><div class="insight-card-label">${escapeHtml(t('insights.played'))}</div></div>
      <div class="insight-card"><div class="insight-card-value">${escapeHtml(formatHours(totals.total_playtime_seconds))}</div><div class="insight-card-label">${escapeHtml(t('insights.playtime'))}</div></div>
      <div class="insight-card"><div class="insight-card-value">${totals.total_sessions}</div><div class="insight-card-label">${escapeHtml(t('insights.sessions'))}</div></div>
    </div>
  `;
}

function renderSpend(spend) {
  const currencies = Array.isArray(spend?.currencies) ? spend.currencies : [];
  if (!currencies.length) {
    return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(t('insights.spend_title'))}</h3><p class="muted">${escapeHtml(t('insights.spend_empty'))}</p></div>`;
  }
  const rows = currencies.map(item => {
    const rate = item.cost_per_hour_cents === null || item.cost_per_hour_cents === undefined
      ? '—' : formatMoney(item.cost_per_hour_cents, item.currency);
    return `<li class="insight-rank-row"><span class="insight-rank-label">${escapeHtml(formatMoney(item.total_cents, item.currency))} · ${escapeHtml(t('insights.spend_games', {count: item.games}))}</span><span class="insight-rank-count">${escapeHtml(formatHours(item.seconds))} · ${escapeHtml(rate)}</span></li>`;
  }).join('');
  const best = (Array.isArray(spend?.best_value) ? spend.best_value : []).map(item =>
    `<li class="insight-rank-row"><span class="insight-rank-label">${escapeHtml(item.name || '')}</span><span class="insight-rank-count">${escapeHtml(formatMoney(item.cost_per_hour_cents, item.currency))}</span></li>`).join('');
  return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(t('insights.spend_title'))}</h3><ol class="insight-rank">${rows}</ol>${best ? `<h4 class="insight-title">${escapeHtml(t('insights.spend_best'))}</h4><ol class="insight-rank">${best}</ol>` : ''}</div>`;
}

function renderTopList(title, items, keyName) {
  if (!items.length) return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(title)}</h3><p class="muted">${escapeHtml(t('insights.no_data'))}</p></div>`;
  const rows = items.map(item => {
    const label = escapeHtml(item[keyName] || 'Unknown');
    const count = item.count ?? 0;
    const hours = item.playtime_seconds !== undefined ? ` • ${escapeHtml(formatHours(item.playtime_seconds))}` : '';
    return `<li class="insight-rank-row"><span class="insight-rank-label">${label}</span><span class="insight-rank-count">${count}${hours}</span></li>`;
  }).join('');
  return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(title)}</h3><ol class="insight-rank">${rows}</ol></div>`;
}

function renderTopGames(items) {
  if (!items.length) return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(t('insights.top_games'))}</h3><p class="muted">${escapeHtml(t('insights.no_data'))}</p></div>`;
  const rows = items.map(item => {
    const label = escapeHtml(item.name || 'Unknown');
    const hours = ` • ${escapeHtml(formatHours(item.playtime_seconds))}`;
    return `<li class="insight-rank-row"><button type="button" class="insight-game-link" data-insight-game="${escapeHtml(item.game_id)}"><span class="insight-rank-label">${label}</span><span class="insight-rank-count">${item.play_count ?? 0}${hours}</span></button></li>`;
  }).join('');
  return `<div class="insight-section"><h3 class="insight-title">${escapeHtml(t('insights.top_games'))}</h3><ol class="insight-rank">${rows}</ol></div>`;
}

function renderReasonChips(reasons) {
  return (reasons || []).map(r => `<span class="radio-chip">${escapeHtml(t(r.key, r.params || {}))}</span>`).join('');
}

function renderRadio(playlist) {
  if (!playlist) return '';
  const picks = playlist.picks || [];
  const notice = playlist.notice_key && playlist.notice_key !== 'radio.notice.ok'
    ? `<p class="muted radio-notice">${escapeHtml(t(playlist.notice_key))}</p>` : '';
  const badge = playlist.fallback ? `<span class="radio-badge">${escapeHtml(t('radio.fallback_badge'))}</span>` : '';
  const rows = picks.map(pick => {
    const mins = pick.estimated_minutes;
    const minsLabel = mins === undefined || mins === null ? '–' : `${mins}m`;
    return `
    <li class="insight-rank-row radio-pick">
      <button type="button" class="insight-game-link" data-insight-game="${escapeHtml(pick.game_id)}"><span class="insight-rank-label">${escapeHtml(pick.name)}</span><span class="insight-rank-count">${escapeHtml(pick.platform)} • ${minsLabel}</span></button>
      <div class="radio-reasons">${renderReasonChips(pick.reasons)}</div>
    </li>`; }).join('');
  return `
    <div class="insight-section radio-card">
      <div class="radio-head"><h3 class="insight-title">${escapeHtml(t('radio.title'))}${badge}</h3><button type="button" class="icon-button" id="radioPlanIt">${escapeHtml(t('itinerary.plan_it'))}</button><button type="button" class="icon-button" id="radioRefresh" aria-label="${escapeHtml(t('radio.refresh'))}" title="${escapeHtml(t('radio.refresh'))}">↻</button></div>
      <p class="muted radio-saved">${escapeHtml(t('radio.saved', { name: playlist.name || 'Backlog Radio' }))}</p>
      ${notice}
      <ol class="insight-rank">${rows || `<li class="muted">${escapeHtml(t('radio.empty'))}</li>`}</ol>
    </div>`;
}

function renderRadarRow(item, canPark) {
  const meta = `${item.days_stalled}d • ${escapeHtml(formatHours(item.observed_seconds))}`;
  const parkBtn = canPark ? `<button type="button" class="icon-button radio-park-btn" data-radio-park="${escapeHtml(item.game_id)}">${escapeHtml(t('radio.radar.park_button'))}</button>` : '';
  return `<li class="insight-rank-row radar-row">
    <button type="button" class="insight-game-link" data-insight-game="${escapeHtml(item.game_id)}"><span class="insight-rank-label">${escapeHtml(item.name)}</span><span class="insight-rank-count">${meta}</span></button>
    <div class="radio-reasons">${renderReasonChips(item.reasons)}</div>${parkBtn}
  </li>`;
}

function renderRadar(radar) {
  if (!radar) return '';
  if (!radar.enough_history) {
    return `<div class="insight-section radio-card"><h3 class="insight-title">${escapeHtml(t('radio.radar.title'))}</h3><p class="muted">${escapeHtml(t('radio.radar.thin'))}</p></div>`;
  }
  const win = radar.winnable || [];
  const park = radar.park || [];
  const empty = !win.length && !park.length ? `<p class="muted">${escapeHtml(t('radio.radar.empty'))}</p>` : '';
  return `
    <div class="insight-section radio-card">
      <h3 class="insight-title">${escapeHtml(t('radio.radar.title'))}</h3>
      ${empty}
      ${win.length ? `<h4 class="radio-sub">${escapeHtml(t('radio.radar.winnable'))}</h4><ol class="insight-rank">${win.map(i => renderRadarRow(i, false)).join('')}</ol>` : ''}
      ${park.length ? `<h4 class="radio-sub">${escapeHtml(t('radio.radar.park'))}</h4><ol class="insight-rank">${park.map(i => renderRadarRow(i, true)).join('')}</ol>` : ''}
    </div>`;
}

function bindRadioControls(body) {
  const refresh = $('radioRefresh');
  if (refresh) {
    refresh.onclick = async () => {
      try {
        await api('/api/v2/insights/radio/refresh', { method: 'POST', body: '{}' });
        // FE-111: both mutations write into state (the radio playlist is
        // persisted, a parked game's progress changes), so the rest of the UI
        // has to see it. loadInsights() alone left the grid on the old data.
        await refresh();
        await loadInsights();
      } catch (error) {
        notify(error.message);
      }
    };
  }
  body.querySelectorAll('[data-radio-park]').forEach(btn => {
    btn.onclick = async () => {
      try {
        const res = await api('/api/v2/insights/radar/park', { method: 'POST', body: JSON.stringify({ game_id: btn.dataset.radioPark }) });
        if (res && res.parked) notify(t('radio.radar.parked', { name: res.name || '' }));
        await refresh();
        await loadInsights();
      } catch (error) {
        notify(error.message);
      }
    };
  });
}

function renderStreak(streak, momentum) {
  const delta = momentum.delta_seconds;
  // formatHours() expects a magnitude: a negative input fell into its
  // "under an hour" branch, so a 5h drop rendered as "-300m".
  const deltaLabel = delta === 0 ? t('insights.momentum_same') : (delta > 0 ? `+${formatHours(delta)} ${t('insights.momentum_vs_prev')}` : `-${formatHours(-delta)} ${t('insights.momentum_vs_prev')}`);
  const flame = streak.current >= 3 ? ' 🔥' : '';
  return `
    <div class="insight-section">
      <h3 class="insight-title">${escapeHtml(t('insights.streak_title'))}</h3>
      <div class="insight-streak">
        <span class="insight-streak-current">${streak.current}${escapeHtml(t('insights.day_streak'))}${escapeHtml(flame)}</span>
        <span class="insight-streak-longest">${escapeHtml(t('insights.longest'))}: ${streak.longest} ${escapeHtml(t('insights.days'))}</span>
        ${streak.last_played ? `<span class="insight-streak-last">${escapeHtml(t('insights.last'))}: ${escapeHtml(streak.last_played)}</span>` : ''}
        <span class="insight-momentum">${escapeHtml(t('insights.last_30d'))}: ${escapeHtml(formatHours(momentum.last_30_days_seconds))} • ${escapeHtml(deltaLabel)}</span>
      </div>
    </div>
  `;
}

async function loadInsights() {
  const panel = $('insightsPanel');
  if (!panel) return;
  const show = AppState.appSettings ? (AppState.appSettings.show_insights !== false) : true;
  if (!show) {
    panel.style.display = 'none';
    return;
  }
  panel.style.display = '';
  ensurePanelHeader();
  const body = $('insightsBody');
  if (!body) return;
  const request = ++loadSeq;
  const days = rangeDays;
  body.innerHTML = `<div class="muted">${escapeHtml(t('insights.loading'))}</div>`;
  try {
    const [data, radioRes, radarRes] = await Promise.all([
      api(`/api/v2/insights/summary?days=${days}`),
      api('/api/v2/insights/radio').catch(() => null),
      api('/api/v2/insights/radar').catch(() => null),
    ]);
    if (request !== loadSeq) return;
    const { heatmap, totals, top_platforms, top_genres, top_games, streak, momentum, spend } = data;
    body.innerHTML = `
      <div class="insights">
        ${renderTotals(totals)}
        ${renderSpend(spend)}
        ${renderRadio(radioRes && radioRes.playlist)}
        ${renderStreak(streak, momentum)}
        <div class="insight-section">
          <h3 class="insight-title">${escapeHtml(t('insights.last_year'))}</h3>
          ${renderHeatmap(heatmap)}
          <div class="insight-legend" aria-hidden="true"><span>${escapeHtml(t('insights.less'))}</span><span class="insight-cell level-0"></span><span class="insight-cell level-1"></span><span class="insight-cell level-2"></span><span class="insight-cell level-3"></span><span class="insight-cell level-4"></span><span>${escapeHtml(t('insights.more'))}</span></div>
        </div>
        <div class="insight-two-col">
          ${renderTopList(t('insights.top_platforms'), top_platforms || [], 'platform')}
          ${renderTopList(t('insights.top_genres'), top_genres || [], 'genre')}
        </div>
        ${renderTopGames(top_games || [])}
        ${renderRadar(radarRes && radarRes.radar)}
        <div id="trailShelfMount"></div>
        <div id="itineraryMount"></div>
        <div id="playerLogMount"></div>
      </div>
    `;
    bindRadioControls(body);
    body.querySelector('#radioPlanIt')?.addEventListener('click', () => openItineraryDialog());
    mountTrailShelf($('trailShelfMount'));
    mountItineraryWidget($('itineraryMount'));
    mountPlayerLog($('playerLogMount'));
    loaded = true;
  } catch (error) {
    if (request !== loadSeq) return;
    body.innerHTML = `<div class="muted">${escapeHtml(t('insights.unavailable'))}: ${escapeHtml(error.message || String(error))}</div>`;
  }
}

function ensurePanelHeader(force) {
  const panel = $('insightsPanel');
  if (!panel || ($('insightsBody') && !force)) return;
  panel.innerHTML = `
    <div class="insights-head">
      <h3 class="insights-title">${escapeHtml(t('library.play_insights'))}</h3>
      <div class="insights-head-actions">
        <button type="button" class="icon-button" id="insightsWrapped" data-i18n="wrapped.open">${t('wrapped.open')}</button>
        <select class="search insights-range" id="insightsRange" aria-label="${escapeHtml(t('insights.range_label'))}">
          <option value="30">${escapeHtml(t('insights.range_30'))}</option>
          <option value="90">${escapeHtml(t('insights.range_90'))}</option>
          <option value="365">${escapeHtml(t('insights.range_365'))}</option>
        </select>
        <button type="button" class="icon-button" id="insightsRefresh" aria-label="${escapeHtml(t('insights.refresh'))}">↻</button>
        <button type="button" class="icon-button" id="insightsToggle" aria-label="${collapsed ? 'Show' : 'Hide'} insights">${collapsed ? '▸' : '▾'}</button>
      </div>
    </div>
    <div id="insightsBody"${collapsed ? ' hidden' : ''}></div>
  `;
  const toggle = $('insightsToggle');
  if (toggle) toggle.onclick = () => {
    collapsed = !collapsed;
    try { localStorage.setItem(COLLAPSE_KEY, collapsed ? '1' : '0'); } catch { /* storage unavailable */ }
    const body = $('insightsBody');
    if (body) body.hidden = collapsed;
    toggle.textContent = collapsed ? '▸' : '▾';
    toggle.setAttribute('aria-label', collapsed ? 'Show insights' : 'Hide insights');
  };
  $('insightsRange').value = String(rangeDays);
  $('insightsRange').onchange = () => {
    rangeDays = Number($('insightsRange').value) || 365;
    try { localStorage.setItem(RANGE_KEY, String(rangeDays)); } catch { /* storage unavailable */ }
    loadInsights();
  };
  $('insightsRefresh').onclick = () => loadInsights();
  $('insightsWrapped').onclick = () => openWrapped();
  // S49: the header is rebuilt on every localechange, but the panel element
  // is not, so an addEventListener here stacked one more app:show-game
  // dispatch per language switch. Bind the delegated listener once.
  if (!panel.dataset.insightLinksBound) {
    panel.dataset.insightLinksBound = '1';
    panel.addEventListener('click', event => {
      const link = event.target.closest('[data-insight-game]');
      if (!link) return;
      document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId: link.dataset.insightGame } }));
    });
  }
}

function bindInsights() {
  rangeDays = storedRange();
  collapsed = storedCollapsed();
  const panel = $('insightsPanel');
  if (panel && typeof IntersectionObserver === 'function' && !observer) {
    observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting) && !loaded) {
        loaded = true;
        loadInsights();
      }
    }, { rootMargin: '160px' });
    observer.observe(panel);
  }
  document.addEventListener('app:state-refreshed', () => {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      refreshTimer = 0;
      const target = $('insightsPanel');
      if (!target || !loaded) return;
      // FE-111: turning `show_insights` back on left the panel on
      // `display: none`, and `offsetParent` is null for such an element -- so
      // the guard below never fired again and the panel stayed hidden until a
      // reload. Reveal it first, then decide whether a repaint is needed.
      const show = AppState.appSettings ? (AppState.appSettings.show_insights !== false) : true;
      if (!show) {
        target.style.display = 'none';
        return;
      }
      if (target.style.display === 'none') {
        target.style.display = '';
        loadInsights();
        return;
      }
      if (target.offsetParent !== null) loadInsights();
    }, REFRESH_DEBOUNCE_MS);
  });
  // The locale dictionary arrives after boot; re-render strings that were
  // built with raw keys before it landed.
  document.addEventListener('localechange', () => {
    if ($('insightsBody')) {
      ensurePanelHeader(true);
      if (loaded) loadInsights();
    }
  });
}

export { loadInsights, bindInsights };
