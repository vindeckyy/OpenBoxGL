#!/usr/bin/env python3
"""Source-level regressions for frontend modules that have no JS test runner.

Node is not part of the toolchain, so these read static/*.js and pin the
shape of each fix: insights momentum sign, constellation hover tooltip,
Wrapped year picker, party-mode Enter handling, and moments auto-capture.
"""
import ast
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
