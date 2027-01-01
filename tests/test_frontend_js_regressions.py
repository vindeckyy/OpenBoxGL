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
    assert "pollSessions()" in refresh, "the panel must refresh via pollSessions()"
    sessions = _src("sessions.js")
    poll = _between(sessions, "async function pollSessions()", "\n    }")
    assert "/api/running" in poll, "pollSessions must read the server's session list"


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
    # FE-125 moved the area to CSS pixels; the guard itself still has to hold, and
    # the backing store is only the fallback before the first resize is measured.
    assert "const area = Math.max(1, areaW * areaH);" in start
    assert "cssW > 0 ? cssW : Number(canvas.width) || 0" in start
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
    assert "statusText(error.message || t('household.sync_failed', { message: String(error || t('common.error')) }));" in publish, (
        "a failed publish left the status line on Publishing"
    )
    pull = _braced_body(src, src.index("async function pullHousehold("))
    assert "statusText(error.message || t('household.sync_failed', { message: String(error || t('common.error')) }));" in pull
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


# ── FE-121..FE-140 (frontend P3 batch 1) ────────────────────────────────────

def test_fe121_whats_new_title_uses_i18n_interpolation():
    src = _src("whatsnew.js")
    body = _function_body(src, "function titleText()")
    assert "t('whats_new.title', { version:" in body, (
        "the title must interpolate through t(), not a hand-rolled .replace"
    )
    assert ".replace('{version}'" not in src
    english = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
    assert "{version}" in english["whats_new"]["title"]
    for locale in ("de", "es", "fr", "pt"):
        data = json.loads((ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8"))
        assert "{version}" in data["whats_new"]["title"], f"{locale} lost the placeholder"


def test_fe122_whats_new_heading_keeps_its_id():
    src = _src("whatsnew.js")
    body = _function_body(src, "function render()")
    assert '<h2 id="whatsNewDialogTitle">' in body, (
        "render() rewrites the heading, so it must re-create the aria-labelledby target"
    )
    dialogs = _src("dialogs.js")
    wire = _function_body(dialogs, "function wireDialogFocus(dialog)")
    assert 'heading.id = `${dialog.id}Title`' in wire, (
        "the shared wiring names `<dialog id>Title`; render() has to match it"
    )


def _relative_luminance(hex_value):
    raw = hex_value.lstrip("#")
    if len(raw) == 3:
        raw = "".join(char * 2 for char in raw)
    channels = []
    for index in (0, 2, 4):
        scaled = int(raw[index:index + 2], 16) / 255
        channels.append(scaled / 12.92 if scaled <= 0.03928 else ((scaled + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(a, b):
    la, lb = _relative_luminance(a), _relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_fe123_danger_text_token_is_aa_on_every_surface():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    root = re.search(r":root\s*\{([^}]*)\}", css, re.S).group(1)
    tokens = {name: value.strip() for name, value in re.findall(r"--([\w-]+)\s*:\s*([^;]+);", root)}
    # `--danger` is a fill: it is only ever measured against `--on-danger`.
    assert _contrast(tokens["on-danger"], tokens["danger"]) >= 4.5
    for surface in ("bg", "surface-card", "surface-field"):
        assert _contrast(tokens["danger-fg"], tokens[surface]) >= 4.5, (
            f"--danger-fg on --{surface} is {_contrast(tokens['danger-fg'], tokens[surface]):.2f}:1"
        )
    # Danger *text* rules read the text token; `--danger` itself stays a fill.
    for selector, rule in re.findall(r"(\.\w[\w .-]*)\s*\{([^}]*)\}", css):
        if "color:var(--danger)" in rule.replace(" ", ""):
            raise AssertionError(f"{selector.strip()} paints --danger as text")
    assert ".danger-button { color:var(--danger-fg);" in css
    for path in sorted((ROOT / "themes").glob("*.css")):
        theme = path.read_text(encoding="utf-8")
        assert "--danger-fg:" in theme, f"{path.name} must redeclare --danger-fg"


def test_fe124_pointer_drag_cannot_burst_past_the_deadzone():
    src = _src("pointer_nav.js")
    assert "const DRAG_DEADZONE = 10;" in src
    assert "const MAX_DRAG_STEPS_PER_MOVE = 1;" in src
    assert "const dragStepSize = Math.max(DRAG_DEADZONE / 2, 12 / scale);" in src, (
        "a step smaller than half the deadzone fires a burst just for crossing it"
    )
    move = _between(src, "const onPointerMove = event => {", "const endDrag = event => {")
    assert "drag.startX += Math.sign(dx) * DRAG_DEADZONE;" in move, (
        "the deadzone is a threshold: its travel must not become steps"
    )
    assert "Math.min(MAX_DRAG_STEPS_PER_MOVE," in move, "one pointermove, one slot"


def test_fe125_constellation_area_is_css_pixels():
    src = _src("constellation.js")
    body = _between(src, "let alpha = 1.0;", "const repel = k * k;")
    assert "cssW > 0 ? cssW : Number(canvas.width) || 0" in body
    assert "cssH > 0 ? cssH : Number(canvas.height) || 0" in body
    assert "Number(canvas.width) * Number(canvas.height)" not in src, (
        "device pixels make the k² repulsion dpr² too strong on HiDPI"
    )


def test_fe126_party_locale_deck_and_gamepad_state():
    src = _src("party.js")
    # A language switch relabels; it no longer rebuilds the wheel (which reset the
    # rotation and put "Spin" back while `spun` said the round was settled).
    handler = _between(src, "document.addEventListener('localechange'", "});")
    assert "renderWheelLabels()" in handler and "renderWheel();" not in handler
    assert "syncPrimary()" in handler
    assert "function primaryLabel() {" in src
    assert "if (spun) return t('party.launch');" in src
    setup = _func_body(src, "function renderSetup()")
    assert "clearDeckSelection()" in setup
    assert "$('partyDeleteDeck')) $('partyDeleteDeck').hidden = true;" in setup, (
        "clearing the deck selection has to hide its Delete button"
    )
    gamepad = _func_body(src, "function partyGamepad(edge)")
    assert "stepMinutes(edge('down') ? 1 : -1);" in gamepad, (
        "a controller-only setup must be able to change the session length"
    )


def test_fe127_bigbox_resets_the_ra_filter_and_restores_mood_after_closing():
    src = _src("bigbox.js")
    open_body = _function_body(src, "function openBigBox()")
    assert "AppState.bigBoxRaFilter = 'all';" in open_body, (
        "a remembered RA filter hid games (or emptied Big Box into the setup wizard)"
    )
    close_body = _function_body(src, "async function closeBigBox()")
    hidden = close_body.index("$('bigBox').hidden = true;")
    mood = close_body.index("applyMoodForGame(game).catch(() => {});")
    assert hidden < mood, (
        "applyMoodForGame() reads #bigBox.hidden; restoring the desktop mood first "
        "took the Big Box branch"
    )


def test_fe128_model_drag_guards_and_idle_gamepad_loop():
    src = _src("model3d.js")
    down = _between(src, "model.addEventListener('pointerdown'", "});")
    assert "if (event.button !== 0) return;" in down, "a right-click must not rotate the model"
    assert "try { model.setPointerCapture?.(event.pointerId); } catch" in down
    assert "drag = { id: event.pointerId," in down
    release = _between(src, "const release = () => {", "};")
    assert "try { model.releasePointerCapture?.(pointerId); } catch" in release
    surface = _between(src, "registerGamepadSurface({", "});")
    assert "wantsLoop: false" in surface, (
        "the tick returns without a pad, so wanting frames spun a 60 fps rAF loop for nothing"
    )


def test_fe129_arcade_room_motion_pointer_and_zone_duplicates():
    src = _src("arcaderoom.js")
    bind = _between(src, "const mq = reducedMotionQuery();", "if (typeof ResizeObserver")
    assert "if (typeof mq.addEventListener === 'function') mq.addEventListener('change', this._onMotionChange);" in bind
    assert "else mq.addListener?.(this._onMotionChange);" in bind, (
        "addListener is the deprecated alias, not a second registration"
    )
    assert "mq.addEventListener?.('change', this._onMotionChange);\n        mq.addListener?.(" not in src
    down = _between(src, "\n  handlePointerDown(event) {", "\n  handlePointerUp(event) {")
    assert "if (event.button !== 0) return;" in down, "a right-click is not a tap"
    draw = _between(src, "const zoneOffsets = [0];", "if (this.museum) {")
    assert "if (drawnZones.has(index)) continue;" in draw, (
        "fewer than three zones wrapped onto themselves and drew duplicates"
    )
    assert "zoneOffsets.push(-step, step);" in draw


def test_fe130_battery_falls_back_when_get_battery_rejects():
    src = _src("battery.js")
    body = _function_body(src, "export async function readBattery(")
    reject_branch = _between(body, "if (typeof navigator !== 'undefined' && typeof navigator.getBattery", "if (!result.present)")
    assert "catch { /* fall through to the native bridge */ }" in reject_branch, (
        "a rejecting getBattery() used to skip /api/native/battery entirely"
    )
    assert "await api('/api/native/battery')" in body
    assert "if (!result.present)" in body


def test_fe131_default_theme_does_not_fetch_the_page_as_css():
    src = _src("settings.js")
    body = _function_body(src, "async function loadTheme(")
    assert "if (href) link.href = href;\n        else link.removeAttribute('href');" in body or (
        "if (href) link.href = href;" in body and "else link.removeAttribute('href');" in body
    ), "an empty href resolves to the document URL and fetches / as CSS"
    assert "link.href = '';" not in body
    assert "const currentHref = link.getAttribute('href') || '';" in body
    assert "if (currentHref && motionMs('--dur-base') > 1) {" in body


def test_fe132_keyboard_capture_is_disarmed_when_settings_close():
    src = _src("settings.js")
    assert "function resetKeyboardCapture() {" in src
    reset = _function_body(src, "function resetKeyboardCapture()")
    assert "keyboardCaptureAction = '';" in reset
    handler = _between(src, "document.addEventListener('keydown', event => {\n      if (!keyboardCaptureAction) return;", "}, true);")
    assert "resetKeyboardCapture();" in handler
    close = _between(src, "$('settingsDialog').addEventListener('close', stopControllerBench);", "\n    $('scanWatched')")
    assert "resetKeyboardCapture" in close, (
        "closing Settings must disarm the capture listener"
    )


def test_fe133_diagnostic_copy_unwraps_the_report_string():
    src = _src("settings.js")
    body = _between(src, "$('copyDiagnosticLog').onclick", "$('syncCloud').onclick")
    assert "JSON.parse(report)" in body, (
        "`report` is already-serialised JSON; stringifying the envelope escaped it twice"
    )
    assert "const text = JSON.stringify(preview, null, 2);" not in body
    assert "typeof report === 'string' ? report : JSON.stringify({ ...preview, report }, null, 2)" in body
    handler = (ROOT / "handlers" / "health.py").read_text(encoding="utf-8")
    assert 'self.send_json(200, {"report": json.dumps(preview, indent=2)})' in handler


def test_fe134_play_queue_and_notification_actions_report_failures():
    src = _src("settings.js")
    queue = _between(src, "document.querySelectorAll('[data-queue-remove]').forEach", "} else if (mode === 'tags') {")
    assert "try {" in queue and "catch (error) { notify(error.message); }" in queue
    notifications = _between(src, "// FE-134: both buttons awaited a POST", "} else {")
    assert notifications.count("catch (error) { notify(error.message); }") >= 2, (
        "mark-read and clear both need a catch"
    )


def test_fe135_artwork_chooser_keeps_the_fallback_kind_and_vets_thumbs():
    src = _src("metadata.js")
    chooser = _function_body(src, "async function openArtworkChooser(")
    assert 'data-kind="${escapeHtml(item.kind || item.type || \'other\')}"' in chooser, (
        "a candidate that only carries `type` must still apply its kind"
    )
    assert 'data-kind="${escapeHtml(item.kind || \'\')}"' not in chooser
    assert 'const kind = item.kind || item.type || \'other\';' in chooser
    helper = _function_body(src, "function thumbUrl(item)")
    assert "HTTP_URL_RE.test(thumb)" in helper, "the thumbnail is an img src: http(s) only"
    assert 'src="${escapeHtml(thumbUrl(item))}"' in chooser


def test_fe136_boolean_enum_collects_from_the_select():
    src = _src("plugin_form.js")
    body = _function_body(src, "export function collectPluginSettings(container)")
    assert "String(input.tagName || '').toUpperCase() === 'SELECT'" in body
    assert "String(input.value).toLowerCase() === 'true' : Boolean(input.checked)" in body, (
        "`.checked` on a <select> is undefined, so the setting was never saved"
    )
    render = _function_body(src, "export function pluginSettingsFields(")
    assert "if (field.enum) {" in render, "the enum branch renders a select before the boolean branch"


def test_fe137_picker_escapes_opens_and_drops_stale_picks():
    src = _src("picker.js")
    assert "import { openDialog, closeDialog } from './dialogs.js';" in src
    assert "if (!dialog.open) openDialog(dialog);" in src
    assert "$('pickerDialog').showModal()" not in src
    assert ".close();" not in src.replace("closeDialog", ""), "raw close() skips the exit animation"
    assert "let pickSeq = 0;" in src
    pick = _function_body(src, "async function doPick(surprise = false)")
    assert "const request = ++pickSeq;" in pick
    assert pick.count("if (request !== pickSeq) return;") == 2
    card = _function_body(src, "function showPick(pick)")
    for key in ("picker.launch", "picker.again", "picker.details"):
        assert "escapeHtml(t('%s'))" % key in card, f"{key} reached innerHTML unescaped"


def test_fe138_labels_dialogs_and_help_tabs():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    # No <label> may wrap more than one labelable control.
    assert '<label class="field wide path-field' not in html
    assert html.count('class="field-label" for="pathField-') >= 27
    assert '<div class="field wide settings-field settings-panel" data-settings-panel="bigbox" data-setting="hide platforms categories playlists big box">' in html
    for field_id in ("bigBoxHiddenPlatforms", "bigBoxHiddenCategories", "bigBoxHiddenPlaylists"):
        assert 'aria-describedby="bigBoxHiddenLabel"' in html
        assert f'for="{field_id}"' in html
    assert '<dialog id="netplayDialog" class="netplay-dialog"' in html
    assert '<div class="netplay-body">' in html
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert ".netplay-body { padding:var(--space-md); max-height:calc(90vh - 8rem); overflow:auto;" in css
    assert '<canvas id="constellationCanvas" class="constellation-surface"' in html
    assert ".constellation-surface { display:block; width:100%; height:100%; border:0;" in css
    help = _src("help.js")
    tabs = _function_body(help, "function renderHelpTabs()")
    assert 'tabindex="${active ? \'0\' : \'-1\'}"' in tabs, (
        "WAI-ARIA tabs need a roving tabindex, not one stop per tab"
    )


def test_fe139_custom_fields_are_dirty_and_prompts_are_translated():
    src = _src("dialogs.js")
    snap = _function_body(src, "function snapshotGameForm()")
    assert "form.querySelectorAll('[data-custom-field]')" in snap, (
        "FormData skips nameless controls, so custom fields never dirtied the form"
    )
    assert "`custom:${input.dataset.customField}=${input.value}`" in snap
    english = json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
    for key in ("a11y.close_dialog", "a11y.ok", "a11y.choose", "a11y.value", "a11y.choice",
                "a11y.target", "a11y.consequence", "a11y.retained", "a11y.recovery",
                "details.back", "netplay.loading", "netplay.unavailable", "netplay.room",
                "netplay.players", "netplay.players_one", "netplay.empty", "netplay.copy"):
        node = english
        for part in key.split("."):
            node = node[part]
        assert isinstance(node, str) and node
    for snippet in ("aria-label=\"Close dialog\"", ">Value<", ">Choice<", ">Choose<"):
        assert snippet not in src, f"hardcoded {snippet} in dialogs.js"
    details = _src("details.js")
    assert "back.textContent = t('details.back');" in details
    netplay = _src("netplay.js")
    assert "'Netplay room'" not in netplay and "'Online play is unavailable.'" not in netplay


def test_fe140_netplay_brackets_ipv6_and_tickets_requests():
    src = _src("netplay.js")
    body = _function_body(src, "function address(row)")
    assert "host.includes(':') && !host.startsWith('[')" in body, (
        "an IPv6 literal needs brackets or host:port is ambiguous"
    )
    assert "`${bracketed}:${row.port}`" in body
    assert "let lobbySeq = 0;" in src
    open_body = _function_body(src, "async function openNetplay()")
    assert "const request = ++lobbySeq;" in open_body
    assert open_body.count("if (request !== lobbySeq) return;") == 2

# --- FE-141 through FE-145 (frontend P3 batch 2) ---------------------------------


def test_fe141_one_eslint_config_scoped_to_the_worker_script():
    """FE-141: static/eslint.config.mjs was an unreferenced copy that drifted.

    Nothing used it (check_frontend.py and CI both point at
    scripts/eslint.config.mjs), it imported globals through a node_modules path
    instead of the package specifier, and it linted the classic search worker as
    an ES module. openbox-dom.d.ts was outside the tsc program entirely.
    """
    assert not (STATIC / "eslint.config.mjs").exists(), (
        "the orphaned duplicate must not come back: scripts/eslint.config.mjs is the config"
    )
    config = (ROOT / "scripts" / "eslint.config.mjs").read_text(encoding="utf-8")
    assert "from 'globals'" in config, "import the package specifier, not a node_modules path"
    assert "from '../scripts/node_modules" not in config, (
        "the config must resolve globals as a package, not through a relative node_modules path"
    )
    assert "'no-unsanitized/method'" not in config, (
        "the plugin is not a dependency, so the rule entry documented a check that never ran"
    )
    assert "sourceType: 'script'" in config and "globals.worker" in config, (
        "worker.search.js is a classic worker, not a module"
    )
    tsconfig = json.loads((ROOT / "scripts" / "tsconfig.json").read_text(encoding="utf-8"))
    assert "../static/openbox-dom.d.ts" in tsconfig["include"], (
        "the DOM shim only applies if tsc loads it"
    )


def test_fe142_timeline_closes_the_history_dialog_before_selecting():
    """FE-142: the selection happened behind the still-open History modal."""
    src = _src("timeline.js")
    body = _function_body(src, "function renderTimelineTab(")
    binding = body[body.index(".timeline-entry"):]
    assert "el.closest('dialog')" in binding, "close whichever dialog hosts the timeline"
    assert binding.index("dialog.close()") < binding.index("app:show-game"), (
        "the dialog must close before the game is selected"
    )
    assert "if (!gameId) return;" in binding


def test_fe143_compare_rows_prefer_the_record_name():
    """FE-143: a changed row showed the raw sync key instead of a game name."""
    body = _function_body(_src("timemachine.js"), "function compareRowName(")
    assert body.index("entry.record?.name") < body.index("entry.name") < body.index("entry.sync_key"), (
        "the record name wins; the sync key is only a last resort"
    )


def test_fe144_household_export_revokes_the_blob_url_lazily():
    """FE-144: a synchronous revoke aborted the download in WebKitGTK."""
    body = _function_body(_src("household.js"), "function exportRecords(")
    assert "setTimeout(() => URL.revokeObjectURL(url), 1000)" in body
    assert "\n  URL.revokeObjectURL(url);" not in body, (
        "revoking in the same task as link.click() cancels the download in WebKitGTK"
    )


def test_fe145_library_counts_use_the_translated_keys():
    """FE-145: "${n} game${n === 1 ? '' : 's'}" stayed English in every locale."""
    src = _src("library.js")
    assert "game${" not in src, "no hand-rolled English plural may survive in library.js"
    assert "t('library.games_count', { count: visible.length })" in src
    assert "t('library.games_in_view', { count: items.length })" in src
    assert "t('library.games_in_platform_view', { count })" in src

    locales = {}
    for locale in ("en", "de", "es", "fr", "pt"):
        locales[locale] = json.loads(
            (ROOT / "locales" / f"{locale}.json").read_text(encoding="utf-8")
        )["library"]
    needed = (
        "games_count",
        "games_count_one",
        "bulk_selected",
        "bulk_shown",
        "local_library_meta",
        "games_in_view",
        "games_in_view_one",
        "games_in_platform_view",
        "games_in_platform_view_one",
        "platform_delete_message",
        "platform_delete_message_one",
    )
    for key in needed:
        missing = [locale for locale, strings in locales.items() if key not in strings]
        assert not missing, f"library.{key} missing from {missing}"


def test_issue101_import_progress_relink_and_reset_ui():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    for dom_id in (
        "inspectArchivesOnImport",
        "relinkMovedOnImport",
        "importProgressPanel",
        "importProgressBar",
        "importProgressCancel",
        "importRelinkReview",
        "importRelinkApply",
        "openRepairFromImports",
        "openDuplicatesFromImports",
        "resetRedoImports",
        "resetLibraryOnly",
        "missingFilesBanner",
    ):
        assert f'id="{dom_id}"' in html, f"missing #{dom_id} in index.html"
    assert 'id="importProgressBar" class="import-progress-bar" role="progressbar"' in html

    settings = _src("settings.js")
    assert "inspect_archives_on_import" in settings
    assert "relink_moved_on_import" in settings
    for endpoint in (
        "/api/v2/import/run",
        "/api/v2/import/progress",
        "/api/v2/import/relink",
        "/api/v2/library/reset",
        "/api/v2/jobs/cancel",
    ):
        assert endpoint in settings, f"settings.js missing {endpoint}"
    reset_fn = _function_body(settings, "function openLibraryResetDialog(")
    assert "openDialog(libraryResetDialog)" in reset_fn
    assert "closeDialog(libraryResetDialog)" in reset_fn
    assert ".showModal(" not in reset_fn
    assert "resetCreateBackup" in reset_fn and "resetDeleteMedia" in reset_fn
    assert "stopImportProgressPolling" in _between(
        settings,
        "$('settingsDialog').addEventListener('close', resetKeyboardCapture);",
        "$('scanWatched').onclick",
    )
    assert "payload.type !== 'import.scan'" in settings

    imports = _src("imports.js")
    assert "reportImportOutcome(preview, result)" in imports
    assert "app:open-import-review" in imports
    assert "notify.imports.relinked_count" in imports

    setup = _src("setup.js")
    assert "subscribe(['job.progress', 'job.finished']" in setup
    assert "onProgress" in _function_body(setup, "async function waitForJob(")
    assert 'role="progressbar"' in _function_body(setup, "function renderLiveProgressBlock(")
    assert "renderLiveProgressBlock(" in _function_body(setup, "function renderPreview(")

    library = _src("library.js")
    assert "data-repair-ambiguous=" in _function_body(library, "function renderRepairBody(")
    apply_fn = _function_body(library, "async function applyRepairPlan(")
    assert "/api/v2/library/repair/apply" in apply_fn
    assert "/api/v2/import/relink" in apply_fn
    banner_fn = _function_body(library, "function renderMissingFilesBanner(")
    assert "missingFilesBanner" in banner_fn
    assert "openRepairWizard()" in banner_fn and "openDuplicatesDialog()" in banner_fn

    activity = _src("activity.js")
    assert "'import.scan': 'Library import'" in activity
    assert '<option value="import.scan">Library import</option>' in activity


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
