const fs = require('fs');
const puppeteer = require('./node_modules/puppeteer');

// Flagship 5 + 3.2 Package D smoke pass: boot with --bigbox (the harness
// navigates to the exact URL the flag produces: base + &deeplink=bigbox),
// assert Big Box is showing, drive the on-screen keyboard, and verify Big Box
// Continue shelf behavior (hidden when empty, visible when populated, TV
// bookmark reveal-on-request, Back selection preservation without double-fire
// across Stage/Hybrid/CoverFlow, and Museum/kiosk/attract suppression).
// Records into `failures` instead of exiting on the first failed check.
const failures = [];

(async () => {
  const executablePath = process.env.PUPPETEER_EXECUTABLE_PATH || (fs.existsSync('/usr/bin/google-chrome') ? '/usr/bin/google-chrome' : undefined);
  const launchOpts = {headless: 'new', args: ['--no-sandbox']};
  if (executablePath) launchOpts.executablePath = executablePath;
  const browser = await puppeteer.launch(launchOpts);
  const page = await browser.newPage();
  // Pin reduced motion for the functional flows: headless Chrome inherits the OS setting, so leaving it unset makes
  // dialog closes synchronous on Windows and animated on Linux.
  await page.emulateMediaFeatures([{name: 'prefers-reduced-motion', value: 'reduce'}]);
  page.on('pageerror', e => failures.push('pageerror: ' + e.message));

  const baseUrl = `http://127.0.0.1:${process.env.PORT}`;
  const token = process.env.TOKEN;
  const deeplink = process.env.SMOKE_DEEPLINK ? `&deeplink=${process.env.SMOKE_DEEPLINK}` : '';
  await page.goto(`${baseUrl}/?token=${token}${deeplink}`, {waitUntil: 'networkidle2', timeout: 20000});
  await new Promise(r => setTimeout(r, 3000));

  // 1. The --bigbox deeplink lands in Big Box.
  const inBigBox = await page.evaluate(() => !document.getElementById('bigBox').hidden);
  if (!inBigBox) failures.push('boot --bigbox did not land in Big Box');

  // 2. Continue shelf is hidden when empty (SEED_BB has no last_played and 0 pins).
  const emptyContinue = await page.evaluate(() => ({
    hintHidden: Boolean(document.getElementById('bigBoxContinueHint')?.hidden),
    menuBtnHidden: Boolean(document.getElementById('bigBoxContinueMenuButton')?.hidden),
  }));
  await page.keyboard.press('c');
  await new Promise(r => setTimeout(r, 300));
  const emptyKeyBlocked = await page.evaluate(() => Boolean(document.getElementById('bigBoxContinue')?.hidden));
  if (!emptyContinue.hintHidden || !emptyContinue.menuBtnHidden || !emptyKeyBlocked) {
    failures.push(`Big Box Continue must stay hidden when empty (${JSON.stringify({...emptyContinue, emptyKeyBlocked})})`);
  }

  // 3. Focusing the hybrid search opens the OSK; typing on it filters the grid.
  const oskOpened = await page.evaluate(() => {
    const search = document.getElementById('bigBoxHybridSearch');
    if (!search || search.hidden) return 'search input not visible';
    search.focus();
    return document.getElementById('bigBoxOsk').hidden ? 'osk did not open' : 'ok';
  });
  if (oskOpened !== 'ok') {
    failures.push('osk open: ' + oskOpened);
  } else {
    const boot = await page.evaluate(() => AppState.bigBoxGames[AppState.bigBoxIndex]?.name || '');
    const prefix = boot.slice(0, 2).toLowerCase();
    await page.evaluate(prefixKeys => {
      const key = label => [...document.querySelectorAll('#bigBoxOsk .osk-key')].find(b => b.textContent === label);
      for (const ch of prefixKeys) key(ch).click();
    }, prefix);
    await new Promise(r => setTimeout(r, 500));
    const filtered = await page.evaluate(() => ({
      query: document.getElementById('bigBoxHybridSearch').value,
      games: AppState.bigBoxGames.map(g => g.name),
    }));
    console.log('osk filter:', JSON.stringify(filtered));
    if (filtered.query !== prefix) failures.push(`osk typed query is ${JSON.stringify(filtered.query)}, expected ${JSON.stringify(prefix)}`);
    if (!filtered.games.includes(boot)) {
      failures.push(`osk filter left ${JSON.stringify(filtered.games)}, expected it to keep ${JSON.stringify(boot)}`);
    }
    await page.evaluate(() => {
      [...document.querySelectorAll('#bigBoxOsk .osk-key')].find(b => b.textContent === '⌫').click();
    });
    await new Promise(r => setTimeout(r, 500));
    const afterBackspace = await page.evaluate(() => ({
      query: document.getElementById('bigBoxHybridSearch').value,
      count: AppState.bigBoxGames.length,
    }));
    if (afterBackspace.query !== prefix.slice(0, 1) || afterBackspace.count < 1) {
      failures.push(`osk backspace left ${JSON.stringify(afterBackspace)}, expected query ${JSON.stringify(prefix.slice(0, 1))} with at least 1 game`);
    }
  }

  // 4. The bigbox_start_at_launch setting alone (no deeplink) boots into Big Box.
  await page.goto(`${baseUrl}/?token=${token}`, {waitUntil: 'networkidle2', timeout: 20000});
  await new Promise(r => setTimeout(r, 2500));
  const settingBooted = await page.evaluate(() => !document.getElementById('bigBox').hidden);
  if (!settingBooted) failures.push('bigbox_start_at_launch did not boot into Big Box');

  // 5. Populate Continue shelf (note-only Moment + pins via real API), verify
  // visibility, TV bookmark reveal-on-request, Back selection preservation
  // across Hybrid / Stage / CoverFlow without double-fire, and Museum/kiosk/attract suppression.
  const apiPost = async (apiPath, body) => {
    const res = await fetch(`${baseUrl}${apiPath}`, {
      method: 'POST',
      headers: {'X-OpenBox-Token': token, 'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    return {status: res.status, data: await res.json()};
  };
  const libRes = await fetch(`${baseUrl}/api/v2/library`, {headers: {'X-OpenBox-Token': token}});
  const libData = await libRes.json();
  const quake = (libData.games || []).find(g => g.name === 'Quake');
  const chrono = (libData.games || []).find(g => g.name === 'Chrono Trigger');
  if (!quake?.game_id || !chrono?.game_id) {
    failures.push('Big Box Continue setup missing seeded Quake/Chrono Trigger game_ids');
  } else {
    const momRes = await apiPost('/api/v2/moments', {
      game_id: quake.game_id,
      note: 'TV secret boss room reminder',
      capture: false,
      resume_state: false,
    });
    const momentId = momRes.data?.item?.moment_id || momRes.data?.moment_id || '';
    const pin1 = await apiPost('/api/v2/library/pins', {action: 'pin', game_id: quake.game_id, moment_id: momentId, expected_revision: 0});
    const pin2 = await apiPost('/api/v2/library/pins', {action: 'pin', game_id: chrono.game_id, expected_revision: 1});
    if (momRes.status >= 300 || !momentId || pin1.status !== 200 || pin2.status !== 200) {
      failures.push(`Big Box Continue seed failed (moment=${momRes.status}, pin1=${pin1.status}, pin2=${pin2.status})`);
    }

    // 5a. Check Stage, Hybrid, CoverFlow: Continue visible, TV bookmark reveal-on-request, Back preserves selection without double-fire.
    let tvRevealChecked = false;
    for (const mode of ['hybrid', 'stage', 'coverflow']) {
      await apiPost('/api/v2/settings', {
        bigbox_mode: mode,
        bigbox_start_at_launch: true,
        museum_kiosk_enabled: false,
      });
      await page.goto(`${baseUrl}/?token=${token}`, {waitUntil: 'networkidle2', timeout: 20000});
      await new Promise(r => setTimeout(r, 2000));

      const vis = await page.evaluate(() => ({
        inBigBox: !document.getElementById('bigBox')?.hidden,
        hintVisible: document.getElementById('bigBoxContinueHint')?.hidden === false,
        menuBtnVisible: document.getElementById('bigBoxContinueMenuButton')?.hidden === false,
        gameCount: AppState.bigBoxGames.length,
      }));
      if (!vis.inBigBox || !vis.hintVisible || !vis.menuBtnVisible) {
        failures.push(`Big Box Continue not visible in ${mode} mode (${JSON.stringify(vis)})`);
        continue;
      }

      // Move to a non-first selection when possible, then open Continue and press Escape (Back).
      if (vis.gameCount > 1) {
        await page.evaluate(() => document.getElementById('bigBox')?.focus());
        await page.keyboard.press('ArrowRight');
        await new Promise(r => setTimeout(r, 250));
      }
      const beforeBack = await page.evaluate(() => ({
        idx: AppState.bigBoxIndex,
        name: AppState.bigBoxGames[AppState.bigBoxIndex]?.name || '',
      }));

      await page.evaluate(() => document.getElementById('bigBox')?.focus());
      await page.keyboard.press('c');
      await new Promise(r => setTimeout(r, 700));
      const opened = await page.evaluate(() => document.getElementById('bigBoxContinue')?.hidden === false);
      if (!opened) {
        failures.push(`pressing 'c' did not open #bigBoxContinue in ${mode} mode`);
        continue;
      }

      if (!tvRevealChecked) {
        const tvCheck = await page.evaluate(() => {
          const toggle = document.getElementById('bigBoxContinueReminderToggle');
          const text = document.getElementById('bigBoxContinueReminderText');
          const hiddenInitially = Boolean(text && text.hidden && toggle?.getAttribute('aria-expanded') === 'false');
          if (toggle) toggle.click();
          const shownAfterClick = Boolean(text && !text.hidden && toggle?.getAttribute('aria-expanded') === 'true' && text.textContent.includes('TV secret boss room reminder'));
          return {hasToggle: Boolean(toggle), hiddenInitially, shownAfterClick};
        });
        console.log('bigbox continue tv reminder:', JSON.stringify(tvCheck));
        if (!tvCheck.hasToggle || !tvCheck.hiddenInitially || !tvCheck.shownAfterClick) {
          failures.push(`Big Box TV bookmark reveal-on-request failed (${JSON.stringify(tvCheck)})`);
        }
        tvRevealChecked = true;
      }

      await page.keyboard.press('Escape');
      await new Promise(r => setTimeout(r, 350));
      const afterBack = await page.evaluate(() => ({
        continueHidden: document.getElementById('bigBoxContinue')?.hidden === true,
        bigBoxStillOpen: document.getElementById('bigBox')?.hidden === false,
        idx: AppState.bigBoxIndex,
        name: AppState.bigBoxGames[AppState.bigBoxIndex]?.name || '',
      }));
      console.log(`bigbox continue Back (${mode}):`, JSON.stringify({beforeBack, afterBack}));
      if (!afterBack.continueHidden || !afterBack.bigBoxStillOpen) {
        failures.push(`Big Box Continue Back double-fired or failed to close in ${mode} (${JSON.stringify(afterBack)})`);
      }
      if (afterBack.name !== beforeBack.name || afterBack.idx !== beforeBack.idx) {
        failures.push(`Big Box Continue Back changed selection in ${mode} (${JSON.stringify({beforeBack, afterBack})})`);
      }
    }

    // 5b. Museum / kiosk mode suppresses Big Box Continue shelf & hotkey.
    await apiPost('/api/v2/settings', {
      bigbox_mode: 'stage',
      bigbox_start_at_launch: true,
      museum_kiosk_enabled: true,
    });
    await page.goto(`${baseUrl}/?token=${token}`, {waitUntil: 'networkidle2', timeout: 20000});
    await new Promise(r => setTimeout(r, 2000));
    await page.evaluate(() => document.getElementById('bigBox')?.focus());
    await page.keyboard.press('c');
    await new Promise(r => setTimeout(r, 300));
    const kioskSuppressed = await page.evaluate(() => ({
      hintHidden: document.getElementById('bigBoxContinueHint')?.hidden === true,
      menuBtnHidden: document.getElementById('bigBoxContinueMenuButton')?.hidden === true,
      panelHidden: document.getElementById('bigBoxContinue')?.hidden === true,
    }));
    console.log('bigbox continue kiosk suppression:', JSON.stringify(kioskSuppressed));
    if (!kioskSuppressed.hintHidden || !kioskSuppressed.menuBtnHidden || !kioskSuppressed.panelHidden) {
      failures.push(`Museum/kiosk mode did not suppress Big Box Continue (${JSON.stringify(kioskSuppressed)})`);
    }

    // 5c. Attract mode (#screenSaver visible) suppresses Continue shelf visibility & openBigBoxContinue().
    await apiPost('/api/v2/settings', {
      bigbox_mode: 'stage',
      bigbox_start_at_launch: true,
      museum_kiosk_enabled: false,
    });
    await page.goto(`${baseUrl}/?token=${token}`, {waitUntil: 'networkidle2', timeout: 20000});
    await new Promise(r => setTimeout(r, 1800));
    const attractSuppressed = await page.evaluate(async () => {
      const bbMod = await import('/static/bigbox.js');
      const saver = document.getElementById('screenSaver');
      if (saver) saver.hidden = false;
      document.dispatchEvent(new CustomEvent('app:state-refreshed'));
      bbMod.openBigBoxContinue();
      const res = {
        hintHidden: document.getElementById('bigBoxContinueHint')?.hidden === true,
        menuBtnHidden: document.getElementById('bigBoxContinueMenuButton')?.hidden === true,
        panelHidden: document.getElementById('bigBoxContinue')?.hidden === true,
      };
      if (saver) saver.hidden = true;
      return res;
    });
    console.log('bigbox continue attract suppression:', JSON.stringify(attractSuppressed));
    if (!attractSuppressed.hintHidden || !attractSuppressed.menuBtnHidden || !attractSuppressed.panelHidden) {
      failures.push(`Attract mode (#screenSaver visible) did not suppress Big Box Continue (${JSON.stringify(attractSuppressed)})`);
    }
  }

  await browser.close();
  if (failures.length) {
    console.error(`BIGBOX SMOKE FAIL ${failures.length} check(s): ${failures.join('; ')}`);
    process.exit(1);
  }
  console.log('BIGBOX SMOKE PASSED');
})().catch(e => { console.error('BIGBOX SMOKE FAIL', e.message); process.exit(1); });
