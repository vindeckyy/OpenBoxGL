/* timeline.js — session history timeline. */
import { $, escapeHtml } from './util.js';
import { t } from './i18n.js';
import { AppState, api, gameForSession, coverSource } from './state.js';

function renderTimelineTab(container) {
  container.innerHTML = `<p data-i18n="common.loading">${t('common.loading')}</p>`;
  api('/api/v2/history/timeline?days=90').then(data => {
    const groups = data.groups || [];
    if (!groups.length) {
      container.innerHTML = `<p data-i18n="timeline.empty">${t('timeline.empty')}</p>`;
      return;
    }
    let html = '';
    for (const group of groups) {
      const date = group.date;
      html += `<div class="timeline-group"><h3 class="timeline-date">${escapeHtml(date)}</h3>`;
      for (const entry of group.entries) {
        const dur = Math.floor((entry.seconds || 0) / 60);
        const rec = entry.recording ? `<span class="timeline-recording" data-i18n="timeline.recording">${t('timeline.recording')}</span>` : '';
        // S42: media() reads `game.id`; this passed the scalar id, so every
        // cover requested /api/media?id=undefined.
        const game = gameForSession({ stable_game_id: entry.game_id });
        const cover = game ? `background-image:url('${escapeHtml(coverSource(game))}')` : '';
        html += `
          <div class="timeline-entry" data-game-id="${escapeHtml(entry.game_id)}">
            <div class="timeline-cover" style="${cover}" role="img"></div>
            <div class="timeline-meta">
              <div class="timeline-name">${escapeHtml(entry.name)}</div>
              <div class="timeline-duration">${dur}m ${rec}</div>
            </div>
          </div>
        `;
      }
      html += '</div>';
    }
    container.innerHTML = html;
    container.querySelectorAll('.timeline-entry').forEach(el => {
      el.onclick = () => {
        const gameId = el.dataset.gameId;
        if (!gameId) return;
        // FE-142: the timeline is a map to the game, not a destination. Selecting
        // a row while #historyDialog was still modal put the selection behind it:
        // the library re-rendered, the user saw the same dialog, and nothing
        // appeared to happen. Close the hosting dialog first -- the patched
        // HTMLDialogElement.close() still plays the exit animation and the
        // dialog's own 'close' handler returns focus to the History button.
        const dialog = el.closest('dialog');
        if (dialog?.open) dialog.close();
        document.dispatchEvent(new CustomEvent('app:show-game', { detail: { gameId } }));
      };
    });
  }).catch(e => { container.innerHTML = `<p>${escapeHtml(e.message)}</p>`; });
}

export { renderTimelineTab };
