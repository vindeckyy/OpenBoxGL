const fs = require('fs');
const puppeteer = require('./node_modules/puppeteer');

// Accessibility smoke for the Settings surfaces (plan W7-08) and the 3.2
// Continue shelf, Add games -> LaunchBox/ES-DE opener, and Recap bookmark controls.
//
// Checks the keyboard contract, not the mouse one: focus moves into dialogs,
// every control is reachable with Tab in document order, every control has an
// accessible name, Escape leaves dialogs cleanly (no keyboard trap), and the
// reduced-motion setting collapses the motion tokens.

const failures = [];

const PANELS = [
  { category: 'library', ids: ['mediaManifestEnabled', 'libraryMoveFolder', 'libraryMoveBrowse', 'libraryIntegrityCheck', 'libraryMovePreview'] },
  { category: 'about', ids: ['compatReportButton'] },
];

(async () => {
  const executablePath = process.env.PUPPETEER_EXECUTABLE_PATH || (fs.existsSync('/usr/bin/google-chrome') ? '/usr/bin/google-chrome' : undefined);
  const launchOpts = {headless: 'new', args: ['--no-sandbox']};
  if (executablePath) launchOpts.executablePath = executablePath;
  const browser = await puppeteer.launch(launchOpts);
  const page = await browser.newPage();
  await page.emulateMediaFeatures([{name: 'prefers-reduced-motion', value: 'reduce'}]);
  const errors = [];
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  await page.goto(`http://127.0.0.1:${process.env.PORT}?token=${process.env.TOKEN}`, {waitUntil: 'networkidle2', timeout: 20000});
  await new Promise(r => setTimeout(r, 2500));

  // 1. Reduced motion collapses the motion tokens (static/app.css).
  const motion = await page.evaluate(() => {
    const root = getComputedStyle(document.documentElement);
    return {
      durBase: (root.getPropertyValue('--dur-base') || '').trim(),
      durSlow: (root.getPropertyValue('--dur-slow') || '').trim(),
    };
  });
  if (!motion.durBase || parseFloat(motion.durBase) > 0.01) {
    failures.push(`reduced motion does not collapse --dur-base (${motion.durBase})`);
  }

  // 2. The settings dialog takes focus.
  await page.evaluate(() => document.getElementById('settingsButton').click());
  await new Promise(r => setTimeout(r, 900));
  const opened = await page.evaluate(() => {
    const dialog = document.getElementById('settingsDialog');
    return { open: !!dialog.open, focusedInside: dialog.contains(document.activeElement) };
  });
  if (!opened.open) failures.push('the settings dialog did not open');
  if (!opened.focusedInside) failures.push('focus did not move into the settings dialog');

  const visited = [];
  for (const panel of PANELS) {
    await page.evaluate((category) => {
      const button = document.querySelector(`#settingsNav button[data-settings-category="${category}"]`);
      if (button) button.click();
    }, panel.category);
    await new Promise(r => setTimeout(r, 400));
    const before = visited.length;
    for (let i = 0; i < 160; i += 1) {
      await page.keyboard.press('Tab');
      const id = await page.evaluate(() => document.activeElement?.id || '');
      if (id) visited.push(id);
      const found = panel.ids.every(wanted => visited.slice(before).includes(wanted));
      if (found) break;
    }
    const panelVisits = visited.slice(before);
    for (const wanted of panel.ids) {
      if (!panelVisits.includes(wanted)) failures.push(`Tab cannot reach #${wanted} in the ${panel.category} panel`);
    }
    // Compare the order the keyboard reached the controls in with their document order.
    const domOrder = await page.evaluate((ids) => {
      const all = Array.from(document.querySelectorAll('*'));
      return ids.slice().sort((a, b) => all.findIndex(el => el.id === a) - all.findIndex(el => el.id === b));
    }, panel.ids);
    const visitOrder = domOrder.filter(id => panelVisits.includes(id))
      .sort((a, b) => panelVisits.indexOf(a) - panelVisits.indexOf(b));
    if (domOrder.join(',') !== visitOrder.join(',')) {
      failures.push(`focus order in the ${panel.category} panel is not document order (${visitOrder.join(',')} vs ${domOrder.join(',')})`);
    }
  }

  // 3. Every Settings control has an accessible name.
  const collectAccessibleNames = async (selectors) => page.evaluate((sels) => {
    const accessibleName = (element) => {
      const aria = element.getAttribute('aria-label');
      if (aria && aria.trim()) return aria.trim();
      const labelledBy = element.getAttribute('aria-labelledby');
      if (labelledBy) return (document.getElementById(labelledBy)?.textContent || '').trim();
      const wrapping = element.closest('label');
      if (wrapping) return (wrapping.textContent || '').trim();
      const forLabel = element.id ? document.querySelector(`label[for="${element.id}"]`) : null;
      if (forLabel) return (forLabel.textContent || '').trim();
      return (element.textContent || '').trim();
    };
    return sels.map((sel) => {
      const element = sel.startsWith('#') || sel.startsWith('[') || sel.includes(' ')
        ? document.querySelector(sel)
        : document.getElementById(sel);
      return { id: sel, present: Boolean(element), name: element ? accessibleName(element) : '' };
    });
  }, selectors);

  const names = await collectAccessibleNames(PANELS.flatMap(panel => panel.ids));
  for (const row of names) {
    if (!row.name) failures.push(`#${row.id} has no accessible name`);
  }

  // 4. Escape leaves the settings dialog: no keyboard trap.
  await page.keyboard.press('Escape');
  await new Promise(r => setTimeout(r, 600));
  const closed = await page.evaluate(() => {
    const dialog = document.getElementById('settingsDialog');
    return { open: !!dialog.open, focusedInside: dialog.contains(document.activeElement) };
  });
  if (closed.open) failures.push('Escape did not close the settings dialog');
  if (closed.focusedInside) failures.push('focus stayed inside the closed dialog');

  // 5. 3.2 Continue shelf (#homeHero) accessible names & keyboard Tab reachability.
  // Ensure at least one game is pinned even when run after desktop smoke mutations.
  const pinnedForA11y = await page.evaluate(async (tok) => {
    const hero = document.getElementById('homeHero');
    if (hero && hero.hidden && AppState.games.length > 0) {
      const target = AppState.games.find(g => !g.hidden && g.game_id) || AppState.games[0];
      const rev = Number(AppState.continueShelf?.revision || 0);
      await fetch('/api/v2/library/pins', {
        method: 'POST',
        headers: {'X-OpenBox-Token': tok, 'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'pin', game_id: target.game_id, expected_revision: rev}),
      });
      const lib = await import('/static/library.js');
      await lib.refresh();
      return target.game_id;
    }
    return '';
  }, process.env.TOKEN);
  await new Promise(r => setTimeout(r, 500));
  const heroA11y = await collectAccessibleNames(['#homeHero', '#homeHeroPlay', '#homeHeroDismiss', '#continueOtherWays > summary']);
  for (const row of heroA11y) {
    if (!row.present || !row.name) {
      failures.push(`Continue shelf control ${row.id} missing or lacks accessible name (${JSON.stringify(row)})`);
    }
  }
  await page.evaluate(() => document.getElementById('homeHeroDismiss')?.focus());
  const heroTabVisited = new Set();
  for (let i = 0; i < 12; i += 1) {
    const info = await page.evaluate(() => ({
      id: document.activeElement?.id || '',
      tag: document.activeElement?.tagName || '',
      inOtherWays: Boolean(document.activeElement?.closest?.('#continueOtherWays')),
    }));
    if (info.id) heroTabVisited.add(info.id);
    if (info.tag === 'SUMMARY' && info.inOtherWays) heroTabVisited.add('continueOtherWaysSummary');
    if (heroTabVisited.has('homeHeroPlay') && heroTabVisited.has('homeHeroDismiss') && heroTabVisited.has('continueOtherWaysSummary')) break;
    await page.keyboard.press('Tab');
  }
  for (const key of ['homeHeroPlay', 'homeHeroDismiss', 'continueOtherWaysSummary']) {
    if (!heroTabVisited.has(key)) failures.push(`Tab cannot reach Continue shelf control ${key}`);
  }

  // 6. 3.2 Add games -> LaunchBox / ES-DE opener: accessible names, focus handoff, Escape close without trap.
  await page.evaluate(() => {
    const btn = document.getElementById('addMenuButton');
    btn?.focus();
    btn?.click();
  });
  await new Promise(r => setTimeout(r, 250));
  const addImportNames = await collectAccessibleNames([
    '#addMenu [data-add-action="launchbox"]',
    '#addMenu [data-add-action="esde"]',
  ]);
  for (const row of addImportNames) {
    if (!row.present || !row.name) {
      failures.push(`Add games importer item ${row.id} missing or lacks accessible name`);
    }
  }
  await page.evaluate(() => document.querySelector('#addMenu [data-add-action="launchbox"]')?.click());
  await new Promise(r => setTimeout(r, 400));
  const importOpened = await page.evaluate(() => ({
    open: Boolean(document.getElementById('metadataDialog')?.open),
    activeId: document.activeElement?.id || '',
  }));
  if (!importOpened.open || importOpened.activeId !== 'launchboxXmlPath') {
    failures.push(`Add games -> LaunchBox did not hand focus to #launchboxXmlPath (${JSON.stringify(importOpened)})`);
  }
  await page.keyboard.press('Escape');
  await new Promise(r => setTimeout(r, 400));
  const importClosed = await page.evaluate(() => {
    const dialog = document.getElementById('metadataDialog');
    return {
      open: Boolean(dialog?.open),
      focusedInside: Boolean(dialog?.contains(document.activeElement)),
    };
  });
  if (importClosed.open || importClosed.focusedInside) {
    failures.push(`Escape did not cleanly close LaunchBox import dialog (${JSON.stringify(importClosed)})`);
  }

  // 7. 3.2 Recap bookmark controls: accessible names, Tab reachability, Escape close without trap.
  await page.evaluate(async () => {
    if (AppState.appSettings) {
      AppState.appSettings.session_recap_enabled = true;
      AppState.appSettings.track_session_history = true;
      AppState.appSettings.museum_kiosk_enabled = false;
    }
    const mod = await import('/static/recap.js');
    const game = AppState.games.find(g => g.name === 'Quake') || AppState.games[0];
    await mod.showSessionRecap({
      launch_id: 'a11y-recap-launch-1',
      game_id: game?.game_id || '',
      name: game?.name || 'Quake',
      seconds: 90,
      started_at: '2026-10-18T20:15:00',
      exit_code: 0,
      screenshots_taken: 0,
      checkpoint: {status: 'saved', capture_id: 'a11y-cap-1', from_this_launch: true},
      vault: {status: 'saved', snapshot_id: 'a11y-snap-1', from_this_launch: true},
    });
  });
  await new Promise(r => setTimeout(r, 400));
  const recapControls = ['#recapBookmarkNote', '#recapKeepCheckpoint', '#recapPinContinue', '#recapSaveBookmark'];
  const recapNames = await collectAccessibleNames(recapControls);
  for (const row of recapNames) {
    if (!row.present || !row.name) {
      failures.push(`Recap bookmark control ${row.id} missing or lacks accessible name (${JSON.stringify(row)})`);
    }
  }
  const recapTabVisited = new Set();
  for (let i = 0; i < 40; i += 1) {
    const id = await page.evaluate(() => document.activeElement?.id || '');
    if (id) recapTabVisited.add(id);
    if (['recapBookmarkNote', 'recapKeepCheckpoint', 'recapPinContinue', 'recapSaveBookmark'].every(k => recapTabVisited.has(k))) break;
    await page.keyboard.press('Tab');
  }
  for (const key of ['recapBookmarkNote', 'recapKeepCheckpoint', 'recapPinContinue', 'recapSaveBookmark']) {
    if (!recapTabVisited.has(key)) failures.push(`Tab cannot reach Recap bookmark control #${key}`);
  }
  await page.keyboard.press('Escape');
  await new Promise(r => setTimeout(r, 400));
  const recapClosed = await page.evaluate(() => {
    const dialog = document.getElementById('recapDialog');
    return {
      open: Boolean(dialog?.open),
      focusedInside: Boolean(dialog?.contains(document.activeElement)),
    };
  });
  if (recapClosed.open || recapClosed.focusedInside) {
    failures.push(`Escape did not cleanly close Recap dialog (${JSON.stringify(recapClosed)})`);
  }

  if (pinnedForA11y) {
    await page.evaluate(async (gid, tok) => {
      const rev = Number(AppState.continueShelf?.revision || 0);
      await fetch('/api/v2/library/pins', {
        method: 'POST',
        headers: {'X-OpenBox-Token': tok, 'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'unpin', game_id: gid, expected_revision: rev}),
      });
    }, pinnedForA11y, process.env.TOKEN);
  }
  if (errors.length) failures.push(...errors);
  console.log('a11y:', JSON.stringify({ motion, names, heroA11y, addImportNames, recapNames, visited: visited.slice(0, 16) }));
  await browser.close();
  if (failures.length) {
    console.error('A11Y SMOKE FAILED');
    failures.forEach(failure => console.error('  ' + failure));
    process.exit(1);
  }
  console.log('A11Y SMOKE PASSED');
})().catch(e => { console.error('A11Y SMOKE ERROR', e.message); console.error(e.stack); process.exit(1); });
