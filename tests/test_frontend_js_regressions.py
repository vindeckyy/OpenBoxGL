#!/usr/bin/env python3
"""Source-level regressions for frontend modules that have no JS test runner.

Node is not part of the toolchain, so these read static/*.js and pin the
shape of each fix: insights momentum sign, constellation hover tooltip,
Wrapped year picker, party-mode Enter handling, and moments auto-capture.
"""
import ast
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"


def _src(name):
    return (STATIC / name).read_text(encoding="utf-8")


def _braced_body(source, start):
    """Return the text between the first `{` at/after `start` and its match."""
    open_at = source.index("{", start)
    depth = 0
    for index in range(open_at, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[open_at + 1:index]
    raise AssertionError("unbalanced braces")


def test_insights_negative_momentum_formats_magnitude():
    src = _src("insights.js")
    line = next(row for row in src.splitlines() if "const deltaLabel" in row)
    # formatHours(negative) hits the "< 1 hour" branch and prints minutes.
    assert "`${formatHours(delta)}" not in line, "negative delta must not go through formatHours unsigned"
    assert "-${formatHours(-delta)}" in line


def test_constellation_hover_updates_tooltip():
    src = _src("constellation.js")
    start = src.index("window.addEventListener('mousemove'")
    body = _braced_body(src, src.index("=>", start))
    after_hover = body[body.index("hovered = n;"):]
    assert "lastMouse = { x: e.clientX, y: e.clientY }" in after_hover, "hover must move the tooltip anchor"
    assert "draw()" in after_hover, "hover must repaint so the tooltip shows after the layout settles"


def test_wrapped_year_select_is_populated():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    match = re.search(r'<select id="wrappedYear">(.*?)</select>', html, re.DOTALL)
    assert match is not None
    src = _src("wrapped.js")
    if "<option" not in match.group(1):
        assert "new Option(" in src, "wrapped.js must fill the empty #wrappedYear select"
        open_body = _braced_body(src, src.index("function openWrapped"))
        assert "syncYearSelect(year)" in open_body


def test_party_enter_on_secondary_buttons_is_not_hijacked():
    src = _src("party.js")
    body = _braced_body(src, src.index("function partyKeydown"))
    # Exactly one Enter path runs primaryAction: the non-button one.
    assert body.count("primaryAction()") == 1, body
    guard = body.index("event.key === 'Enter' && tag !== 'BUTTON'")
    assert body.index("primaryAction()") > guard


def _server_progress_labels():
    tree = ast.parse((ROOT / "handlers" / "moments.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "labels" for t in node.targets):
            return {ast.literal_eval(k): ast.literal_eval(v) for k, v in zip(node.value.keys, node.value.values, strict=True)}
    raise AssertionError("labels map not found in handlers/moments.py")


def test_moments_progress_trigger_understands_labels():
    # Labels are scored by pure.js::progressScore, which moments.js imports. tests/js/pure.test.mjs
    # pins the values; this pins that the table matches the server's labels.
    src = _src("moments.js")
    assert "Number(game?.progress" not in src, "Number('Beaten') is NaN; progress labels must be scored"
    assert "progressScore(" in src and "from './pure.js'" in src, "moments.js must score progress through pure.js"
    match = re.search(r"const PROGRESS_LABEL_SCORES = \{([^}]*)\}", _src("pure.js"))
    assert match, "pure.js must hold the progress label table"
    client = {key: float(value) for key, value in re.findall(r"(\w+):\s*([\d.]+)", match.group(1))}
    assert client == _server_progress_labels(), (client, _server_progress_labels())


def test_moments_autocapture_skips_newly_added_games():
    src = _src("moments.js")
    start = src.index("document.addEventListener('app:state-refreshed'")
    body = _braced_body(src, src.index("=>", start))
    skip = body.index("if (!previousSnapshots.has(gameId)) continue;")
    assert skip < body.index("autoMomentTrigger("), "new games must be skipped before diffing"


def test_setup_readiness_normalizes_by_platform_shapes():
    # FE-11: Rust sent `by_platform` as an object keyed by platform while Python
    # sent an array, and pre-3.2.1 rows carry no `total`, so Step 5 threw on
    # `.map`. The normalizer must accept both shapes and derive the total.
    src = _src("setup.js")
    body = _braced_body(src, src.index("function byPlatformRows("))
    assert "Array.isArray(" in body, "the Python array shape must be accepted"
    assert "Object.entries(" in body, "the legacy Rust object shape must be accepted"
    assert "row.total" in body and "ready + " in body, (
        "a row without `total` must sum ready + warning + blocked"
    )
    readiness = _braced_body(src, src.index("function renderReadiness("))
    assert "byPlatformRows(preflight)" in readiness, "renderReadiness must use the normalizer"
    assert "by_platform" not in readiness, "renderReadiness must not map the raw field"


# ── FE-15..FE-29 (frontend P1 batch) ────────────────────────────────────────

def _between(source, start_marker, end_marker):
    """Slice from `start_marker` to the next `end_marker` after it."""
    start = source.index(start_marker)
    return source[start:source.index(end_marker, start)]


def test_fe15_highscore_import_picks_a_folder():
    # The server reads a folder (`highscores.json`, or every file in it), so a
    # file picker could never supply a path the import would accept.
    for name in ("library.js", "bigbox.js"):
        src = _src(name)
        assert "nativePickFolder('Choose a MAME high score folder')" in src, (
            f"{name} must pick the folder /api/highscores/import expects"
        )
        assert "Choose a MAME high score file" not in src, (
            f"{name} still offers a single-file picker to a folder-only route"
        )


def test_fe16_one_hybrid_search_handler_and_query_free_platform_tabs():
    app = _src("app.js")
    assert "$('bigBoxHybridSearch').oninput" not in app, (
        "the legacy oninput clobbered DNA smart results on the same keystroke"
    )
    bigbox = _src("bigbox.js")
    assert "scheduleBigBoxSmartSearch(" in bigbox
    assert "'bigBoxHybridSearch')?.addEventListener('input'" in bigbox, (
        "bigbox.js must own the hybrid search input"
    )
    tabs = _between(bigbox, "const platforms = [...new Set(", ")].sort();")
    assert "ignoreQuery: dnaSearchMode() === 'smart'" in tabs, (
        "smart-mode platform tabs must not be re-filtered by the literal query"
    )


def test_fe17_unspecified_platform_matches_the_empty_platform():
    src = _src("bigbox.js")
    assert "(game.platform || 'Unspecified') === AppState.bigBoxPlatform" in src, (
        "the platform filter must compare the same key the tab row renders"
    )
    assert "result.filter(game => game.platform === AppState.bigBoxPlatform)" not in src


def test_fe18_reader_opens_local_files_through_the_file_uri_helper():
    util = _src("util.js")
    assert "function localFileUri(" in util and "localFileUri," in util
    assert "encodeURIComponent).join('/')" in util, "each path segment must be encoded"
    state = _src("state.js")
    assert "async function nativeOpenLocalFile(" in state
    assert "nativeOpenExternal, nativeOpenLocalFile," in state
    reader = _src("reader.js")
    assert "nativeOpenLocalFile(path)" in reader
    assert "`file://${encodeURI(path)}`" not in reader, (
        "encodeURI leaves # and ? literal and misparses Windows drive letters"
    )
    assert "/api/v2/extra/launch" in reader and "kind: 'documents'" in reader, (
        "browser mode must fall back to the server-side document launcher"
    )
    assert "AppState.readerHostLaunch = customUrl ? null :" in reader, (
        "the host fallback must only name a real documents[index] entry"
    )


def test_fe19_reader_pad_surface_outranks_the_generic_modal_handler():
    reader = _src("reader.js")
    registration = _between(reader, "registerGamepadSurface({", "});")
    assert "priority: 6" in registration, (
        "priority 20 sits below gamepad.js's modal handler (8) and never runs"
    )
    assert "priority: 20" not in reader
    poll = _between(reader, "function pollReaderGamepads()", "registerGamepadSurface({")
    assert "document.hasFocus()" in poll, "an unfocused window must not page the reader"
    assert "stopGamepadLoop()" in poll
    opened = _between(reader, "$('readerDialog').showModal();", "ensureGamepadLoop();")
    assert "consumeGamepadButtons()" in opened, "the opening Confirm must not page forward"
    closed = _between(reader, "$('readerDialog')?.addEventListener('close'", "});")
    assert "consumeGamepadButtons()" in closed, "the closing Back must not fire underneath"


def test_fe21_bigbox_overlays_keep_their_own_keys():
    app = _src("app.js")
    block = _between(app, "$('bigBox').onkeydown", "if (!$('screenSaver').hidden)")
    assert "bigBoxContinueOpen()" in block and "bigBoxPauseOpen()" in block, (
        "the Continue and Pause overlays own Enter/Space/arrows while open"
    )
    assert "closest('input,textarea,select,[contenteditable=\"true\"]')" in block, (
        "typing in a Big Box field must not run a shortcut"
    )
    bigbox = _src("bigbox.js")
    assert "bigBoxContinueOpen" in bigbox and "bigBoxPauseOpen" in bigbox
    exports = _between(app, "import { openBigBox,", "from './bigbox.js';")
    assert "bigBoxContinueOpen" in exports and "bigBoxPauseOpen" in exports


def test_fe22_pointer_nav_separates_cancel_from_activate():
    nav = _src("pointer_nav.js")
    assert "isIgnored" in nav, "the caller must be able to exclude its overlays"
    assert "surface.addEventListener('pointercancel', cancelDrag)" in nav, (
        "a cancelled pointer is not a tap"
    )
    assert "surface.addEventListener('pointercancel', finishDrag)" not in nav
    down = _between(nav, "const onPointerDown = event => {", "};")
    reset = down.index("suppressClick = false;")
    guard = down.index("if (!dragEnabled")
    assert reset < guard, "suppressClick must be cleared before any early return"
    bigbox = _src("bigbox.js")
    assert "isIgnored: pointerPressIgnored" in bigbox
    selector = _between(bigbox, "const POINTER_IGNORED_SELECTOR =", ";")
    for overlay in ("#bigBoxPause", "#bigBoxContinue", "#partyOverlay", "#screenSaver", ".model-3d"):
        assert overlay in selector, f"{overlay} clicks must not activate the stage game"


def test_fe23_museum_mode_survives_the_toggle():
    room = _src("arcaderoom.js")
    keydown = _between(room, "handleKeyDown(event) {", "\n  isActionTarget(")
    toggle = keydown.index("this.toggleMuseumMode();")
    assert "this.noteActivity()" not in keydown[:toggle], "noteActivity exits museum mode"
    assert "return;" in keydown[toggle:keydown.index("let handled", toggle)], (
        "the M branch must return instead of falling through to noteActivity"
    )
    pad = _between(room, "const edge = key => current[key]", "this.gamepadState = current;")
    assert "anyEdge" in pad, "museum mode must exit on the button edge, not its level"
    menu_branch = _between(pad, "} else if (edge('menu')) {", "} else {")
    assert "toggleMuseumMode()" in menu_branch and "this.noteActivity()" not in menu_branch


def test_fe24_arcade_room_leaves_dialogs_and_buttons_alone():
    room = _src("arcaderoom.js")
    keydown = _between(room, "handleKeyDown(event) {", "\n  isActionTarget(")
    assert "document.querySelector('dialog[open]')" in keydown, (
        "a launch-confirm or kiosk-PIN dialog owns the keyboard while it is open"
    )
    assert "isActionTarget(" in keydown
    assert "event.stopPropagation();" in keydown, "handled room keys must not also reach the app"
    target = _between(room, "isActionTarget(target) {", "}")
    assert "'button, a, summary" in target


def test_fe25_closing_bigbox_drops_every_overlay():
    bigbox = _src("bigbox.js")
    pause = _between(bigbox, "function bigBoxPauseOpen() {", "}")
    assert "$('bigBox') && !$('bigBox').hidden" in pause, (
        "the pause panel is only an active surface while Big Box is up"
    )
    close = _between(bigbox, "async function closeBigBox() {", "function applyBigBoxDnaResults")
    for call in ("closeBigBoxPause()", "closeParty()", "closeOsk(false)"):
        assert call in close, f"closeBigBox must tear down {call}"


def test_fe26_pause_actions_refresh_the_session_list():
    bigbox = _src("bigbox.js")
    handler = _between(bigbox, "[data-pause-action]", "[data-pause-doc]")
    assert "lastIndexOf(':')" in handler, "a launch_id may itself contain a colon"
    assert ".split(':')" not in handler
    assert "refreshRunningGames()" in handler
    stop = handler.index("if (action === 'stop' || action === 'kill')")
    assert handler.index("refreshRunningGames()", stop) > stop
    refresh = _between(bigbox, "async function refreshRunningGames()", "\n    }")
    assert "/api/running" in refresh, "the panel must read the server's session list"


def test_fe27_osk_survives_number_and_date_inputs():
    osk = _src("osk.js")
    assert "function oskSelection(" in osk and "try {" in osk
    assert "input.selectionStart ?? value.length" not in osk, (
        "reading selectionStart on type=number throws InvalidStateError"
    )
    assert osk.count("= oskSelection(input, value)") == 2


def test_fe28_gamepad_honours_a_prevented_cancel():
    gamepad = _src("gamepad.js")
    assert "const allowed = dialog.dispatchEvent(new Event('cancel'" in gamepad
    assert "if (allowed && dialog.open) dialog.close();" in gamepad, (
        "a cancel listener that calls preventDefault must keep the dialog open"
    )
    assert "dialog.dispatchEvent(new Event('cancel', { cancelable: true }));\n      if (dialog.open) dialog.close();" not in gamepad
    primary = _between(gamepad, "const primary = [...dialog.querySelectorAll", ";")
    assert "!el.hidden" in primary and "closest('[hidden]')" in primary, (
        "the .primary fallback must skip controls the dialog has hidden"
    )


def test_fe29_constellation_never_divides_by_zero():
    src = _src("constellation.js")
    start = _between(src, "function startSim() {", "const repel = k * k;")
    assert "!data?.nodes?.length" in start, "an empty graph must not reach the physics step"
    assert "Math.max(1, Number(canvas.width) * Number(canvas.height) || 0)" in start
    assert "Math.max(1, Math.sqrt(" in start, "k is a divisor: it must never be 0"
    clamp = _between(src, "function clampStep(fx, fy) {", "let alpha")
    assert "!Number.isFinite(len)" in clamp, "a NaN force must not poison node coordinates"



# ── FE-80..FE-99 (frontend P2 batch 2) ──────────────────────────────────────

def _func_body(source, marker):
    """Body of the function starting at `marker`, skipping a destructuring parameter list."""
    start = source.index(marker)
    index = source.index("(", start)
    depth = 0
    while index < len(source):
        if source[index] == "(":
            depth += 1
        elif source[index] == ")":
            depth -= 1
            if depth == 0:
                break
        index += 1
    return _braced_body(source, index)


def test_fe80_wheel_labels_and_gradient_share_an_origin():
    # conic-gradient measures 0deg at 12 o'clock and runs clockwise, like the
    # slice labels' rotate(); `from -90deg` turned the bands off their labels.
    src = _src("party.js")
    gradient = next(line for line in src.splitlines() if "conic-gradient(" in line)
    assert "conic-gradient(from 0deg," in gradient, gradient
    assert "from -90deg" not in gradient
    labels = _between(src, 'labels += `<span class="party-slice-label"', "</span>`;")
    assert "rotate(${angle.toFixed(2)}deg)" in labels
    assert "const angle = i * seg + seg / 2;" in src


def test_fe81_next_round_clamps_the_queue_index():
    src = _src("party.js")
    resolver = _braced_body(src, src.index("function currentGame()"))
    assert "Math.min(last, index)" in resolver, "the index must be clamped into the queue"
    assert "const game = queueGames[queueIndex]" not in src, "every render path reads the game through currentGame()"
    next_round = _braced_body(src, src.index("async function nextRound()"))
    empty = next_round.index("if (!queueGames.length)")
    assert "renderSetup()" in next_round[empty:], "an emptied queue returns to setup"
    assert "party.empty" in next_round[empty:]


def test_fe82_constellation_loads_are_ticketed():
    src = _src("constellation.js")
    body = _braced_body(src, src.index("async function loadAndRender()"))
    assert "const gen = ++loadGen;" in body
    assert "gen !== loadGen || !dialog?.open" in body, "a superseded or closed load must stop"
    assert "clearCanvas()" in body, "an empty or failed reply must not leave the old graph painted"
    start = _between(src, "function startSim() {", "const repel = k * k;")
    assert "if (!dialog?.open)" in start, "a closed dialog must not run the layout"


def test_fe83_tooltip_is_anchored_outside_the_dialog_transform():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    tooltip = next(line for line in css.splitlines() if line.strip().startswith(".constellation-tooltip {"))
    assert "position:absolute" in tooltip, tooltip
    canvas = next(line for line in css.splitlines() if line.strip().startswith(".constellation-canvas {"))
    assert "position:relative" in canvas, "the canvas wrap is the tooltip's containing block"
    src = _src("constellation.js")
    place = _braced_body(src, src.index("function placeTooltip("))
    assert "offsetParent" in place and "clientLeft" in place
    assert "tip.style.left = (lastMouse.x + 12)" not in src


def test_fe84_unchecking_every_kind_asks_for_nothing():
    src = _src("constellation.js")
    body = _braced_body(src, src.index("async function loadAndRender()"))
    guard = body.index("if (!kinds.length)")
    assert body.index("const payload = await api(") > guard, "no request when no kind is selected"
    assert "kinds.join(',')" in body[guard:]
    for name in ("en", "de", "es", "fr", "pt"):
        catalog = json.loads((ROOT / "locales" / f"{name}.json").read_text(encoding="utf-8"))
        assert catalog["constellation"].get("no_kinds"), name


def test_fe85_constellation_pointer_and_resize_guards():
    src = _src("constellation.js")
    assert "if (e.target !== canvas) return;" not in src, "the tooltip ate the hover"
    move = _braced_body(src, src.index("window.addEventListener('mousemove'"))
    assert "canvas.getBoundingClientRect()" in move
    click = _braced_body(src, src.index("canvas.onclick = e => {"))
    assert click.index("if (dragged)") < click.index("pointOnCanvas"), "a drag is not a tap"
    assert "dialog.close();" in click, "the modal must close before the app selects the game"
    resize = _braced_body(src, src.index("window.addEventListener('resize'"))
    assert "if (!dialog?.open) return;" in resize


def test_fe86_model_keys_drag_and_lock():
    src = _src("model3d.js")
    apply = _braced_body(src, src.index("const apply = (angle ="))
    assert "clampAngle(angle, rotationLock, 'y')" in apply
    assert "clampAngle(angleX, rotationLock, 'x')" in apply
    keydown = _braced_body(src, src.index("model.addEventListener('keydown'"))
    assert "event.stopPropagation();" in keydown, "arrow keys must not also move Big Box"
    assert "dragged" in src and "event.stopPropagation();" in _braced_body(src, src.index("model.addEventListener('click'"))
    gamepad = _braced_body(src, src.index("function rotateFullscreenModel("))
    assert "clampAngle(angle + delta, lock, 'y')" in gamepad
    bigbox = _src("bigbox.js")
    coverflow = _between(bigbox, "document.querySelector('[data-coverflow-strip]')?.addEventListener('click'", "});")
    assert "if (index === AppState.bigBoxIndex) return;" in coverflow, "re-rendering the active card reset the cover"


def test_fe87_bulk_media_knows_the_error_state():
    src = _src("media.js")
    status = _func_body(src, "function renderBulkMediaStatus(")
    assert "state === 'error'" in status, "an errored job used to render a blank line"
    assert "notify.media.bulk_failed" in status
    watch = _braced_body(src, src.index("async function watchBulkMedia()"))
    assert "notify.media.bulk_failed" in watch, "a failed job must not toast as finished"
    open_manager = _braced_body(src, src.index("async function openMediaManager()"))
    assert "watchBulkMedia()" in open_manager, "reopening mid-job must resume the poller"


def test_fe88_clips_remember_capture_and_index_zero():
    src = _src("clips.js")
    assert "function rememberClip(" in src
    capture = _func_body(src, "async function captureClip(")
    assert "rememberClip(" in capture, "openClip() right after a capture needs the clip on the game"
    assert "gameId(options.gameId || game)" not in capture
    game_id = _func_body(src, "function gameId(")
    assert "value === null" in game_id and "value === undefined" in game_id, "row index 0 is a real id"


def test_fe89_controller_swap_uses_the_pre_pass_values():
    src = _src("settings.js")
    body = _func_body(src, "async function validateControllerMap(")
    assert "const committed = new Map(" in body
    assert "input.dataset.previous = input.value;" not in body.split("const seen")[1].split("for (const input of inputs)")[0], (
        "`previous` must not be rewritten mid-pass"
    )
    assert "displaced.value = committed.get(edited)" in body
    assert body.rindex("input.dataset.previous = input.value;") > body.index("for (const input of inputs) {")


def test_fe90_setup_chips_install_flatpak_and_chunk_preflight():
    src = _src("setup.js")
    install_chip = _braced_body(src, src.index("document.querySelectorAll('[data-install-chip]')"))
    assert "'install_flatpak'" in install_chip, "the Install chip must install"
    emulator_chip = _braced_body(src, src.index("document.querySelectorAll('[data-emulator-chip]')"))
    assert "install_flatpak" in emulator_chip
    apply = _func_body(src, "async function applyEmulatorChoice(")
    assert "if (action !== 'review')" in apply, "the server has no review decision"
    preflight = _func_body(src, "async function runPreflightBatch(")
    assert "PREFLIGHT_BATCH_LIMIT" in preflight and "items.slice(start" in preflight
    assert "state.decisions.get(item.candidate_id)?.platform" in preflight


def test_fe91_detected_profiles_add_only_the_offered_ones():
    src = _src("settings.js")
    handler = _between(src, "if ($('useDetected')) $('useDetected').onclick", "};")
    assert "Object.entries(result.detected).map" not in handler
    assert "detected.map(" in handler


def test_fe92_emulator_settings_keep_the_toggles_and_every_platform():
    src = _src("settings.js")
    assert "managedDraft" in src and "skipDraft" in src, "the checkboxes render from the draft"
    assert "function stashEmulatorPlatform(" in src
    assert "function emulatorDirtyPlatforms(" in src
    submit = _braced_body(src, src.index("form.onsubmit", src.index("async function openEmulatorSettings(")))
    assert "stashEmulatorPlatform();" in submit
    assert "emulatorDirtyPlatforms()" in submit
    assert "for (const name of platforms)" in submit


def test_fe93_memories_import_reports_failure():
    src = _src("settings.js")
    body = _braced_body(src, src.index("if ($('memoriesImportNow'))"))
    assert "jobState === 'done'" in body
    assert "settings.memories_import_failed" in body and "settings.memories_import_cancelled" in body


def test_fe94_gamescope_rows_get_unique_ids():
    src = _src("settings.js")
    handler = _braced_body(src, src.index("if ($('addGamescopePreset')) $('addGamescopePreset').onclick"))
    assert "gamescopePresetRow({}, container.querySelectorAll('[data-preset-row]').length)" not in handler
    assert "rowId" in handler and "reduce(" in handler


def test_fe95_match_review_filter_state_follows_the_click():
    src = _src("metadata.js")
    filters = _braced_body(src, src.index("function renderClassFilters()"))
    assert "classList.toggle('active'" in filters
    load = _func_body(src, "async function loadMatchItems(")
    assert "reviewState.loadGen" in src
    assert "finally" in load, "a failed load must clear `loading`"
    assert load.index("gen !== reviewState.loadGen") < load.index("renderMatchList()")


def test_fe96_settings_visibility_stays_in_its_dialog():
    src = _src("settings.js")
    visibility = _braced_body(src, src.index("function applySettingsVisibility()"))
    assert "document.querySelectorAll('.settings-field')" not in visibility
    assert "(dialog || document).querySelectorAll('.settings-field')" in visibility
    plugin_settings = _func_body(src, "async function openPluginSettings(")
    assert "settingsField: false" in plugin_settings
    assert "document.querySelectorAll('[data-plugin-clear-secret]:checked')" not in plugin_settings
    assert "form.querySelectorAll('[data-plugin-clear-secret]:checked')" in plugin_settings
    form = _src("plugin_form.js")
    wrapper = _between(form, "const wrapper = settingsField", ";")
    assert "settingsField = true" in form
    assert "data-settings-panel=\"plugins\"" in wrapper and ": 'class=\"field wide\"'" in wrapper, (
        "the settings markers must be optional for callers outside the Settings dialog"
    )
    storefront = _src("storefront.js")
    assert "settingsField: false" in storefront, "the storefront form is not a Settings field"


def test_fe97_search_worker_and_fallback_agree():
    worker = _src("worker.search.js")
    assert "candidates && candidates.length ? candidates : games" in worker, "[] is not a search answer"
    assert "function alternateNamesOf(" in worker
    assert "_workerIndex.refresh === refresh" in worker, "the index is keyed by the library refresh"
    library = _src("library.js")
    assert "function mainThreadSearch(" in library
    parity = _braced_body(library, library.index("async function verifyWorkerParity("))
    assert "const main = mainThreadSearch(query, games);" in parity, "parity compared the worker with itself"
    facets = _braced_body(library, library.index("function applyFacetCounts("))
    assert "data.error" in facets and "setFacetBusy(false)" in facets, "an error must clear aria-busy"
    assert "refresh: libraryRefresh()" in library


def test_fe98_hash_round_trip_is_clean():
    src = _src("router.js")
    sync = _braced_body(src, src.index("export function syncHash()"))
    assert "(location.hash || '#/') === next" in sync, "an absent hash is the default view"
    assert "try {" in sync and "catch" in sync
    apply_body = _braced_body(src, src.index("export function applyHash()"))
    assert "else if (reset) reset();" in apply_body, "an omitted key is a cleared key"
    assert "AppState.platform = 'all'" in apply_body


def test_fe99_theme_contrast_tokens():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "--bigbox-status-fg:var(--bigbox-copy)" in css
    assert ".trophy-card.is-locked { opacity:.72; }" not in css, "dimming the card dimmed its text"
    assert ".trophy-card.is-locked .trophy-card-icon { opacity:.55; }" in css
    for path in sorted((ROOT / "themes").glob("*.css")):
        theme = path.read_text(encoding="utf-8")
        assert "--mood-ink: var(--white);" not in theme, f"{path.name}: white ink on a bright brand"
        assert "--mood-ink: var(--on-active);" in theme



# ── FE-100..FE-120 (frontend P2 batches 3 and 4) ────────────────────────────

def test_fe100_i18n_plural_fallback_is_locale_first():
    src = _src("i18n.js")
    body = _braced_body(src, src.index("function t(key, params)"))
    # The active locale's base key must be consulted before any English variant.
    active = body.index("pluralVariant(key, params, _strings)")
    base = body.index("const val = deepGet(_strings, key);")
    english_variant = body.index("pluralVariant(key, params, enStrings)")
    assert active < base < english_variant, (
        "an English `_one` variant must not outrank a translated base string"
    )
    assert "?? deepGet(_enStrings" not in src, "no silent fallback inside pluralVariant"


def test_fe100_locales_carry_no_untranslated_prose():
    # Only proper nouns (Steam, ESRB, IGDB, ...) may be identical to English; a
    # sentence or a multi-word UI label that is still English is a missed string.
    allow = {
        "nav.big_box", "settings.bigbox", "help.g_bigbox_term", "help.g_resume_term",
        "trophy.progress", "trophy.rules.old_school.name", "trash.in_playlists",
        "notify.server.cloud_sync_failed_body", "duplicates.row_stats",
        "reader.page", "moments.count", "moments.count_one",
    }

    def flat(node, prefix=""):
        out = {}
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                out.update(flat(value, path))
            else:
                out[path] = value
        return out

    english = flat(json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8")))
    for locale in ("de", "es", "fr", "pt"):
        data = flat(json.loads((ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8")))
        untranslated = [
            key for key, value in english.items()
            if isinstance(value, str) and " " in value.strip()
            and data.get(key) == value and key not in allow
        ]
        assert not untranslated, f"locales/{locale}.json still English: {sorted(untranslated)[:6]}"


def _function_body(source, signature):
    """Body of the function whose declaration starts at `signature`."""
    start = source.index(signature)
    brace = source.index(") {", start) + 2
    return _braced_body(source, brace)


def test_fe101_destructive_confirm_is_not_the_default_action():
    body = _function_body(_src("dialogs.js"), "function confirmAction(")
    assert "okBtn.className = destructive ? 'danger-button' : 'primary'" in body, (
        "a destructive confirm must not render as the primary call to action"
    )
    assert "focusTarget || (destructive ? 'cancel' : 'confirm')" in body, (
        "a destructive prompt must default-focus Cancel"
    )


def test_fe102_game_dialog_keeps_cross_platform_profiles():
    body = _function_body(_src("dialogs.js"), "async function openGameDialog(")
    assert "filter(name => !platformName || name === platformName)" not in body, (
        "hiding the other platforms' profiles wiped a cross-platform launch_profile"
    )
    assert "profileNames.filter(name => name !== platformName)" in body
    assert "if (currentProfile && !ordered.includes(currentProfile)) ordered.push(currentProfile)" in body


def test_fe103_context_menu_is_clamped_and_respects_selects():
    src = _src("dialogs.js")
    body = _braced_body(src, src.index("function openContextMenu("))
    assert "Math.max(8, Math.min(event.clientX" in body
    assert "Math.max(8, Math.min(event.clientY" in body
    menu = _braced_body(src, src.index("menu.addEventListener('keydown'"))
    assert "closest('select, input, textarea" in menu, "arrow keys must not be stolen from the playlist select"
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    assert '<select id="contextPlaylist"' in html


def test_fe104_palette_arrows_repaint_without_refetching():
    src = _src("palette.js")
    assert "function paintResults()" in src
    keys = _braced_body(src, src.index("function handleKeydown("))
    assert "paintResults();" in keys and "renderResults();" not in keys, (
        "arrow keys must repaint the rows they already have, not re-run the search"
    )
    assert "selectedIndex = 0;" in _between(src, "paletteInput.addEventListener('input'", "});"), (
        "typing must reset the highlighted row"
    )
    locale = _between(src, "document.addEventListener('localechange'", "\n  });")
    assert locale.index("paletteDialog.contains(document.activeElement)") < locale.index("paletteDialog.remove();"), (
        "the focus test has to run before the dialog is removed"
    )


def test_fe105_error_banner_lives_in_the_top_layer():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    match = re.search(r'<div class="error-banner" id="errorBanner"[^>]*>', html)
    assert match and 'popover="manual"' in match.group(0), "a z-index cannot outrank an open modal dialog"
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    banner = next(row for row in css.splitlines() if ".error-banner {" in row)
    assert "z-index" not in banner
    assert "inset:auto auto 64px 50%" in banner, "the UA popover inset must be overridden"
    state = _src("state.js")
    reveal = _braced_body(state, state.index("function revealErrorBanner()"))
    assert "banner.showPopover()" in reveal and "banner.hidden = false" in reveal
    dialogs = _src("dialogs.js")
    show_modal = _braced_body(dialogs, dialogs.index("HTMLDialogElement.prototype.showModal = function"))
    assert "raiseErrorBanner();" in show_modal, "a dialog opened after the banner would cover it"


def test_fe106_shift_m_uses_the_stable_session_id():
    src = _src("navigation.js")
    body = _braced_body(src, src.index("function handleKey("))
    assert "gameForSession(session)" in body, "session.game_id is a row index on the Python backend"
    assert "String(item.game_id) === String(session?.game_id)" not in body
    gamepad = _function_body(src, "function pollNavigationGamepads(")
    play = gamepad[gamepad.index("} else if (action === 'play') {"):]
    assert "card.click();" in play.split("} else if (action === 'back')")[0], (
        "gamepad A must activate the focused card, not just re-focus it"
    )
    locale = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
    assert "Open details" in locale["help"]["shortcut_play"], (
        "Enter opens the details pane; it does not launch the game"
    )


def test_fe107_save_management_disabled_is_handled():
    src = _src("sessions.js")
    backups = _braced_body(src, src.index("async function loadBackups("))
    assert "Array.isArray(result?.backups)" in backups
    assert "result?.enabled === false" in backups
    manifest = _between(src, "let manifest;", "const dialog = document.createElement('dialog');")
    assert "Array.isArray(manifest?.files)" in manifest and "manifest?.enabled === false" in manifest
    discover = _braced_body(src, src.index("async function discoverSaves("))
    assert "Array.isArray(result?.candidates)" in discover and "result?.enabled === false" in discover


def test_fe108_manual_recap_reopens_the_same_launch():
    src = _src("recap.js")
    assert "async function showSessionRecap(payload, { force = false } = {})" in src, (
        "the dedupe needs an opt-out for the manual path"
    )
    assert "if (!force && launchId && launchId === _lastShownLaunchId) return;" in src
    assert "showSessionRecap(payload, { force: true })" in src
    stopped = _braced_body(src, src.index("async function showSessionRecapForStopped("))
    assert "launchId = ''" in src[src.index("async function showSessionRecapForStopped("):].split("{")[0]
    assert "payload.launch_id = String(launchId)" in stopped


def test_fe109_resume_affordance_is_sequence_guarded():
    src = _src("moments.js")
    assert "let resumeAffordanceSeq = 0;" in src
    body = _braced_body(src, src.index("async function mountResumeAffordance("))
    assert "const request = ++resumeAffordanceSeq;" in body
    assert "request !== resumeAffordanceSeq" in body, "a late probe must not paint the previous game's button"
    assert "body.expected_capture_id = captureId;" in body, "a stale checkpoint must be refused, not resumed"
    assert "if (settings.rethrow) throw error;" in src
    assert "silent: true, rethrow: true" in src, "the interactive path must surface POST failures"


def test_fe110_health_issue_rows_and_undo_outcomes():
    src = _src("health.js")
    rows = _braced_body(src, src.index("async function loadIssuePage("))
    assert "raw === undefined || raw === ''" in rows, "Number('') is 0, which selects the first game"
    assert "button.dataset.healthGid" in rows
    bind = _braced_body(src, src.index("function bindDialog("))
    assert "delete body.dataset.loaded;" in bind, "a hidden dimension kept the previous source's issues"
    assert "await refresh();" in bind or "await refresh();" in src
    undo = _braced_body(src, src.index("function showHealthUndoToast("))
    assert "result?.undone === false" in undo, "undone:false is not a successful undo"
    fix = _braced_body(src, src.index("async function fixDimension("))
    assert "await refresh();" in fix and "render();" not in fix, "a fix has to reload the library state"


def test_fe111_insights_panel_recovers_and_range_switches_do_not_race():
    src = _src("insights.js")
    assert "let loadSeq = 0;" in src
    load = _braced_body(src, src.index("async function loadInsights("))
    assert "const request = ++loadSeq;" in load and "if (request !== loadSeq) return;" in load
    refreshed = _braced_body(src, src.index("document.addEventListener('app:state-refreshed'"))
    assert "target.style.display === 'none'" in refreshed, "re-enabling show_insights left the panel hidden"
    assert "import { refresh } from './library.js';" in src
    radio = _braced_body(src, src.index("function bindRadioControls("))
    assert radio.count("await refresh();") == 2, "both mutations write state and need a refresh"


def test_fe112_time_machine_keeps_filter_changes():
    src = _src("timemachine.js")
    assert "let loadingEvents = false;" not in src, "dropping a second load lost the new filter"
    load = _braced_body(src, src.index("async function loadEvents("))
    assert "const request = ++eventsSeq;" in load and "if (request !== eventsSeq) return;" in load
    preview = _braced_body(src, src.index("async function previewRevert("))
    assert "plan.noop === true" in preview, "a no-op revert must not ask for destructive consent"
    assert "await refresh();" in preview, "a revert changes library state"


def test_fe113_milestones_mark_seen_reports_the_written_state():
    # The response is what the client paints; it has to be computed after the write.
    handler = (ROOT / "handlers" / "playerlog.py").read_text(encoding="utf-8")
    body = handler[handler.index("    if mark_seen:"):handler.index("    handler.send_json(200, report)")]
    assert "state, _ = transact_state(_mark)" in body
    assert body.index("transact_state") < body.index("report = compute_milestones(state")
    rust = (ROOT / "crates" / "openbox-http" / "src" / "handlers" / "playerlog.rs").read_text(encoding="utf-8")
    compute_at = rust.index("let report = compute_milestones(&state")
    transact_at = rust.index("let write = ctx.app.transact_state")
    assert transact_at < compute_at, "Rust must rebuild the report from the state it wrote"


def test_fe114_household_challenge_cards_use_the_title():
    src = _src("household.js")
    assert "challenge.title || challenge.challenge_id" in src
    publish = _braced_body(src, src.index("async function publishHousehold("))
    assert "statusText(error.message || t('household.sync_failed'));" in publish, (
        "a failed publish left the status line on Publishing"
    )
    pull = _braced_body(src, src.index("async function pullHousehold("))
    assert "statusText(error.message || t('household.sync_failed'));" in pull
    py = (ROOT / "pkg" / "parity" / "parity_household.py").read_text(encoding="utf-8")
    progress = py[py.index("def challenge_progress("):]
    assert '"title": title,' in progress.split("def challenge_winner(")[0]
    rs = (ROOT / "crates" / "openbox-sync" / "src" / "household.rs").read_text(encoding="utf-8")
    assert '"title": title,' in rs


def test_fe115_running_sessions_match_on_the_stable_id():
    src = _src("continue_shelf.js")
    body = _function_body(src, "export function selectContinueShelf(")
    loop = _braced_body(body, body.index("for (const session of Array.isArray(runningGames)"))
    assert "session?.stable_game_id" in loop, "the Python backend puts the row index in game_id"
    assert "!/^\\d+$/.test(legacy)" in loop, "a numeric game_id is a row index, not an identity"


def test_fe116_more_like_this_does_not_reschedule_the_old_query():
    src = _src("dna.js")
    body = _braced_body(src, src.index("export function dnaMoreLikeThis(name)"))
    assert "setDnaSearchMode('smart', { search: false })" in body, (
        "searching for the previous query overwrote the more-like-this results"
    )
    assert "clearTimeout(_timer);" in body
    assert "let _bbSeq = 0;" in src
    schedule = _braced_body(src, src.index("export function scheduleBigBoxSmartSearch("))
    assert "if (request !== _bbSeq) return;" in schedule


def test_fe117_dynamic_dialogs_are_disposed_through_one_path():
    dialogs = _src("dialogs.js")
    body = _braced_body(dialogs, dialogs.index("function disposeDialog(dialog)"))
    assert "dialog.addEventListener('close', () => dialog.remove(), { once: true })" in body
    assert "if (dialog.open) closeDialog(dialog);" in body
    assert "disposeDialog," in dialogs
    for name in ("sessions.js", "deals.js", "playerlog.js", "itinerary.js", "trail.js"):
        src = _src(name)
        assert "disposeDialog" in src, f"{name} still removes its dialog synchronously"
        assert "closeDialog(dialog); dialog.remove();" not in src, f"{name} removes before the close lands"
        assert "dialog.remove();" not in src.replace("dialog.addEventListener('close', () => dialog.remove()", ""), name


def test_fe118_job_failures_and_api_rejections_are_reported():
    state = _src("state.js")
    helper = _braced_body(state, state.index("function jobFailure(job)"))
    assert "state === 'missing'" in helper and "state === 'cancelled'" in helper
    assert "jobFailure," in state
    trail = _src("trail.js")
    assert "jobFailure(await waitForJob" not in trail and "const failure = jobFailure(job);" in trail
    deals = _src("deals.js")
    assert "const failure = jobFailure(job);" in deals
    itinerary = _src("itinerary.js")
    assert "jobFailure(await waitForJob(out.job_id))" in itinerary
    for name in ("deals.js", "itinerary.js", "activity.js"):
        src = _src(name)
        assert "notify(error.message ||" in src, f"{name} must report a rejected await"


def test_fe119_trail_ignores_out_of_order_responses():
    src = _src("trail.js")
    assert "let rowsSeq = 0;" in src
    assert "let loadSeq = 0;" in src
    assert "const gameCardSeq = new WeakMap();" in src
    assert src.count("if (request !== rowsSeq) return;") == 2
    assert src.count("if (request !== loadSeq) return;") == 1
    assert "if (gameCardSeq.get(container) !== request || !container.isConnected) return;" in src


def test_fe120_mastery_and_wrapped_guard_their_dialogs():
    for name, loader in (("mastery.js", "loadMastery"), ("wrapped.js", "loadWrapped")):
        src = _src(name)
        assert "if (!dialog.open) dialog.showModal();" in src, f"{name}: showModal() throws when already open"
        assert "let loadSeq = 0;" in src
        body = _braced_body(src, src.index(f"async function {loader}("))
        assert "const request = ++loadSeq;" in body and "if (request !== loadSeq) return;" in body
    mastery = _src("mastery.js")
    assert "if (!rendered) html =" in mastery, "an empty decade rendered a blank body"
    state = _src("state.js")
    assert "(game.platform || 'Unspecified') === effectivePlatform" in state, (
        "the Unspecified row in the completion ranking matched no games"
    )

def test_pp212_moment_resume_ignores_rolling_staleness_and_hardcore():
    """A Moment snapshot is independent of the rolling `state.json` checkpoint,
    and RA hardcore makes every resume attempt a 409."""
    src = _src("moments.js")
    body = _braced_body(src, src.index("function canResumeItem("))
    assert "!status?.stale" not in body and "status.stale" not in body.replace(
        "`status.stale`", ""
    ), "canResumeItem must not gate on the rolling-state `stale` flag"
    assert "hardcore_restricted" in body, "canResumeItem must respect RA hardcore"
    assert "adapter_id" in body, "canResumeItem must compare adapter ids"
    shelf = _src("continue_shelf.js")
    # Start from the body brace, not the destructured parameter list.
    shelf_start = shelf.index("export function isBookmarkSnapshotLoadable(")
    shelf_body = _braced_body(shelf, shelf.index(") {", shelf_start) + 1)
    assert "hardcore_restricted" in shelf_body, (
        "isBookmarkSnapshotLoadable must not offer a button that 409s"
    )


if __name__ == "__main__":
    tests = sorted((name, obj) for name, obj in list(globals().items()) if name.startswith("test_") and callable(obj))
    failures = 0
    for name, test in tests:
        try:
            test()
            print(f"PASS {name}")
        except AssertionError as error:
            print(f"FAIL {name}: {error}")
            failures += 1
    if failures:
        print(f"SOME FAIL ({failures} of {len(tests)})")
        raise SystemExit(1)
    print(f"ALL PASS ({len(tests)} tests)")
