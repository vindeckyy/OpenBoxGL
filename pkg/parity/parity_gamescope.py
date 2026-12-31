"""Portable Steam gamescope guest helpers for OpenBox.

Detection is env-based; xprop and kiosk browsers are best-effort.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pkg.platform_compat import (
    IS_LINUX,
    IS_MACOS,
    IS_WINDOWS,
    browser_application_commands,
    child_pids as _platform_child_pids,
    external_open_disabled,
    launch_kwargs,
    open_path,
    url_opener_command,
    windows_process_table as _platform_process_table,
)


# Dedicated id for OpenBox UI windows. Not 769 (Steam / main client).
OPENBOX_STEAM_GAME_ID = 413091001

KIOSK_BROWSERS = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "brave-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
)

#: Kiosk/app windows never use Firefox: it needs ``--new-window`` plus its own
#: sizing flags, so `kiosk_command` treats everything else as Chromium-family.
KIOSK_FIREFOX_MARKER = "firefox"

FLATPAK_BROWSERS = (
    "org.chromium.Chromium",
    "com.google.Chrome",
    "com.brave.Browser",
    "com.microsoft.Edge",
)


def is_gamescope_guest(environ=None, force=False):
    """Return True when running under gamescope or --game-mode was requested."""
    if force:
        return True
    env = environ if environ is not None else os.environ
    if str(env.get("GAMESCOPE_WAYLAND_DISPLAY", "")).strip():
        return True
    # Steam sets this in Game Mode even when the gamescope env is not exported (some Deck firmware).
    if str(env.get("STEAM_GAMESCOPE_RESTRICTED", "")).strip():
        return True
    desktop = " ".join(
        [
            str(env.get("XDG_CURRENT_DESKTOP", "")),
            str(env.get("XDG_SESSION_DESKTOP", "")),
            str(env.get("DESKTOP_SESSION", "")),
        ]
    ).casefold()
    if "gamescope" in desktop:
        return True
    return False


def should_nest_gamescope(environ=None, force=False):
    """Never nest gamescope when already a guest."""
    return not is_gamescope_guest(environ=environ, force=force)


def game_mode_url(base_url):
    """Append deeplink=bigbox to a local OpenBox UI URL."""
    parts = urlsplit(str(base_url))
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["deeplink"] = "bigbox"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _installed_browser(finder, *, allow_firefox):
    """First installed argv prefix from the platform's browser candidate list.

    ``browser_application_commands()`` is where the macOS/Windows absolute install
    paths live, so it is always consulted -- an injected ``which`` only replaces
    the PATH lookup and must not hide those entries.
    """
    for name in browser_application_commands():
        if not allow_firefox and KIOSK_FIREFOX_MARKER in name.casefold():
            continue
        if os.sep in name or name.startswith("/") or Path(name).is_absolute():
            if Path(name).is_file():
                return [name]
            continue
        path = finder(name)
        if path:
            return [path]
    return None


def resolve_kiosk_browser(which=None, run=None):
    """Return argv prefix for a kiosk/--app browser, or None.

    Mirrors Rust ``gamescope.rs::resolve_kiosk_browser``: the platform's browser
    candidates without Firefox, then a Flatpak browser.
    """
    finder = which or shutil.which
    runner = run or subprocess.run
    browser = _installed_browser(finder, allow_firefox=False)
    if browser:
        return browser
    flatpak = finder("flatpak")
    if flatpak and IS_LINUX:
        for app_id in FLATPAK_BROWSERS:
            try:
                result = runner(
                    [flatpak, "info", app_id],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if getattr(result, "returncode", 1) == 0:
                return [flatpak, "run", app_id]
    return None


def resolve_app_window_browser(which=None, run=None):
    """Return argv for a chrome-less app window, or None; Chromium uses --app=URL, Firefox falls back to --new-window.

    Same order as Rust ``gamescope.rs::resolve_app_window_browser``: the kiosk
    list, then any browser the platform advertises (Firefox included), then a
    plain ``firefox`` on PATH.
    """
    finder = which or shutil.which
    browser = resolve_kiosk_browser(which=finder, run=run)
    if browser:
        return browser
    resolved = _installed_browser(finder, allow_firefox=True)
    if resolved:
        return resolved
    firefox = finder(KIOSK_FIREFOX_MARKER)
    if firefox:
        return [firefox]
    return None


def is_firefox_argv(browser_argv):
    """Whether an argv launches a Firefox-family browser.

    Firefox takes ``--new-window`` plus a positional URL and sizes the window
    with ``--width``/``--height``; Chromium takes ``--app=URL`` and
    ``--window-size=W,H``. Only the argv says which it is: a Flatpak browser
    starts with ``flatpak run``, so the binary name alone cannot decide.
    """
    return any("firefox" in str(arg).casefold() for arg in (browser_argv or []))


def kiosk_command(browser_argv, url, width=None, height=None):
    """Build a single-window browser command for the OpenBox UI URL."""
    if not browser_argv:
        raise ValueError("No browser argv provided.")
    args = list(browser_argv)
    if is_firefox_argv(args):
        args.extend(["--new-window", url])
        if width and height:
            try:
                args.extend(["--width", str(int(width)), "--height", str(int(height))])
            except (ValueError, TypeError):
                pass
        return args
    # Every Flatpak browser OpenBox launches is Chromium-family: it rejects
    # ``--width``/``--height`` and needs ``--app=`` for the chrome-less window.
    args.extend([f"--app={url}", "--new-window"])
    if width and height:
        try:
            args.append(f"--window-size={int(width)},{int(height)}")
        except (ValueError, TypeError):
            pass
    return args


def host_helper_env(environ=None):
    """Env for xdg-open/host browsers without AppImage library overrides or secrets.

    The helper is a *host* process, so it also must not inherit the server's
    ``OPENBOX_TOKEN`` or provider credentials: anything it starts (a browser
    extension, a remote page's local helper) would read them. ``DISPLAY`` and the
    ``XDG_*``/``WAYLAND_DISPLAY`` variables stay, because the window needs them.
    """
    env = dict(environ if environ is not None else os.environ)
    for key in ("LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY"):
        env.pop(key, None)
    _strip_secret_env(env)
    return env


def open_ui(url, *, guest=False, force_game_mode=False, native_window=False, width=None, height=None, popen=None, browser_open=None, which=None, environ=None):
    """Open the UI; use a kiosk/app window when guest/game-mode or requested."""
    target = game_mode_url(url) if (guest or force_game_mode) else url
    opener = popen or subprocess.Popen
    browse = browser_open or webbrowser.open
    helper_env = host_helper_env(environ)
    # A headless run (a gate, a test, a server) must not touch the desktop.
    # An injected launcher is the caller's own choice, so the switch only
    # blocks the real one.
    desktop_blocked = external_open_disabled() and popen is None
    browser_blocked = external_open_disabled() and browser_open is None
    if guest or force_game_mode or native_window:
        if guest or force_game_mode:
            browser = resolve_kiosk_browser(which=which)
            mode = "kiosk"
        else:
            browser = resolve_app_window_browser(which=which)
            mode = "app"
        if browser and not desktop_blocked:
            try:
                process = opener(
                    kiosk_command(browser, target, width=width, height=height),
                    env=helper_env,
                    **launch_kwargs(),
                )
            except OSError:
                browser = None
            else:
                pid = getattr(process, "pid", None)
                return {"url": target, "mode": mode, "browser": browser[0], "pid": pid}
    finder = which or shutil.which
    if IS_MACOS and not desktop_blocked:
        # The system opener is the injected launcher, so a caller (and a
        # test) decides what actually happens instead of a browser window
        # opening behind the user's back.
        try:
            process = opener([url_opener_command(), target], env=helper_env, **launch_kwargs())
        except OSError:
            process = None
        else:
            return {
                "url": target,
                "mode": "default",
                "browser": "",
                "pid": getattr(process, "pid", None),
            }
    if IS_WINDOWS and not desktop_blocked:
        try:
            open_path(target)
        except OSError:
            pass
        else:
            return {"url": target, "mode": "default", "browser": "", "pid": None}
    xdg = finder("xdg-open") if IS_LINUX else None
    if xdg and not desktop_blocked:
        try:
            process = opener([xdg, target], env=helper_env, **launch_kwargs())
        except OSError:
            process = None
        else:
            return {
                "url": target,
                "mode": "xdg-open",
                "browser": xdg,
                "pid": getattr(process, "pid", None),
            }
    if not browser_blocked and not browse(target):
        # webbrowser could not open anything either; fail loud so a
        # double-click launch is not a black hole.
        print(f"OpenBox server running at {target} — no window opener available; open this URL manually.",
              file=sys.stderr)
    elif browser_blocked:
        print(f"OpenBox server running at {target} — no window opener available; open this URL manually.",
              file=sys.stderr)
    return {"url": target, "mode": "webbrowser", "browser": "", "pid": None}


def steam_game_id_for(game):
    """Steam App ID when present; otherwise a stable synthetic id for props."""
    if not isinstance(game, dict):
        return OPENBOX_STEAM_GAME_ID
    raw = str(game.get("steam_app_id") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    seed = "|".join(
        [
            str(game.get("source") or ""),
            str(game.get("heroic_app_id") or ""),
            str(game.get("lutris_id") or ""),
            str(game.get("gameyfin_id") or ""),
            str(game.get("path") or ""),
            str(game.get("name") or ""),
        ]
    )
    digest = hashlib.sha1(seed.encode("utf-8", errors="replace")).hexdigest()
    # Keep out of Steam's reserved low range; stay below signed 32-bit.
    return 700_000_000 + (int(digest[:8], 16) % 200_000_000)


def set_steam_game_prop(window_id, app_id, *, xprop=None, display=None, runner=None):
    """Best-effort set STEAM_GAME on an X11 window. Returns True on success."""
    if window_id is None or str(window_id).strip() == "":
        return False
    try:
        app = int(app_id)
    except (TypeError, ValueError):
        return False
    binary = xprop or shutil.which("xprop")
    if not binary:
        return False
    env_display = display if display is not None else os.environ.get("DISPLAY", "")
    if not str(env_display).strip():
        return False
    run = runner or subprocess.run
    cmd = [
        binary,
        "-id",
        str(window_id),
        "-f",
        "STEAM_GAME",
        "32c",
        "-set",
        "STEAM_GAME",
        str(app),
    ]
    try:
        result = run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "DISPLAY": str(env_display)},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _child_pids(pid):
    """Return pid plus descendants (best-effort on this platform)."""
    try:
        root = int(pid)
    except (TypeError, ValueError):
        return []
    if IS_WINDOWS:
        return _windows_child_pids(root)
    if IS_MACOS:
        return _macos_child_pids(root)
    try:
        entries = os.listdir("/proc")
    except OSError:
        return [root]
    found = {root}
    changed = True
    while changed:
        changed = False
        for name in entries:
            if not name.isdigit():
                continue
            child = int(name)
            if child in found:
                continue
            try:
                status = Path("/proc", name, "status").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parent = None
            for line in status.splitlines():
                if line.startswith("PPid:"):
                    try:
                        parent = int(line.split()[1])
                    except (IndexError, ValueError):
                        parent = None
                    break
            if parent in found:
                found.add(child)
                changed = True
    return sorted(found)


def _windows_child_pids(pid):
    """Return pid plus descendants using the Windows process table."""
    found = {pid}
    changed = True
    while changed:
        changed = False
        for entry in _platform_process_table():
            child = entry.get("pid")
            parent = entry.get("parent")
            if child and parent in found and child not in found:
                found.add(child)
                changed = True
    return sorted(found)


def _macos_child_pids(pid):
    """Return pid plus descendants using the macOS process table."""
    found = {pid}
    frontier = {pid}
    while frontier:
        current = frontier.pop()
        for child in _platform_child_pids(current):
            if child not in found:
                found.add(child)
                frontier.add(child)
    return sorted(found)


def _window_ids_for_pid(pid, *, xdotool=None, wmctrl=None, runner=None, display=None):
    env_display = display if display is not None else os.environ.get("DISPLAY", "")
    if not str(env_display).strip() or pid is None:
        return []
    run = runner or subprocess.run
    ids = []
    pids = {str(value) for value in _child_pids(pid)}
    xdotool_bin = xdotool or shutil.which("xdotool")
    if xdotool_bin:
        for candidate in sorted(pids):
            try:
                result = run(
                    [xdotool_bin, "search", "--pid", candidate],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                    env={**os.environ, "DISPLAY": str(env_display)},
                )
            except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
                continue
            if getattr(result, "returncode", 1) != 0:
                continue
            for line in str(result.stdout or "").splitlines():
                text = line.strip()
                if text and text not in ids:
                    ids.append(text)
    if ids:
        return ids
    wmctrl_bin = wmctrl or shutil.which("wmctrl")
    if not wmctrl_bin:
        return []
    try:
        result = run(
            [wmctrl_bin, "-lp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "DISPLAY": str(env_display)},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if getattr(result, "returncode", 1) != 0:
        return []
    for line in str(result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        window_id, owner = parts[0], parts[2]
        if owner in pids and window_id not in ids:
            ids.append(window_id)
    return ids


def _window_ids_by_flag(flag, value, *, xdotool=None, runner=None, display=None):
    if not value:
        return []
    binary = xdotool or shutil.which("xdotool")
    if not binary:
        return []
    env_display = display if display is not None else os.environ.get("DISPLAY", "")
    if not str(env_display).strip():
        return []
    run = runner or subprocess.run
    try:
        result = run(
            [binary, "search", flag, str(value)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "DISPLAY": str(env_display)},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if getattr(result, "returncode", 1) != 0:
        return []
    return [line.strip() for line in str(result.stdout or "").splitlines() if line.strip()]


def _window_ids_by_name(name, **kwargs):
    return _window_ids_by_flag("--name", name, **kwargs)


def _window_ids_by_class(class_name, **kwargs):
    return _window_ids_by_flag("--class", class_name, **kwargs)


def mark_process_windows(
    pid,
    app_id,
    *,
    attempts=8,
    delay=0.25,
    sleep=None,
    window_name=None,
    window_class=None,
    **kwargs,
):
    """Poll for windows and set STEAM_GAME. Best-effort across X11/Xwayland."""
    waiter = sleep or time.sleep
    marked = []
    lookup_kwargs = {k: kwargs[k] for k in ("xdotool", "wmctrl", "runner", "display") if k in kwargs}
    for _ in range(max(1, int(attempts))):
        candidates = []
        if pid is not None:
            candidates.extend(_window_ids_for_pid(pid, **lookup_kwargs))
        if window_name:
            candidates.extend(
                _window_ids_by_name(
                    window_name,
                    xdotool=kwargs.get("xdotool"),
                    runner=kwargs.get("runner"),
                    display=kwargs.get("display"),
                )
            )
        if window_class:
            candidates.extend(
                _window_ids_by_class(
                    window_class,
                    xdotool=kwargs.get("xdotool"),
                    runner=kwargs.get("runner"),
                    display=kwargs.get("display"),
                )
            )
        for window_id in candidates:
            if window_id in marked:
                continue
            if set_steam_game_prop(
                window_id,
                app_id,
                xprop=kwargs.get("xprop"),
                display=kwargs.get("display"),
                runner=kwargs.get("runner"),
            ):
                marked.append(window_id)
        if marked:
            break
        waiter(delay)
    return marked


def is_steam_launch(args):
    """True when argv launches through Steam (Input/overlay stay with Steam)."""
    if not args:
        return False
    joined = " ".join(str(part) for part in args).casefold()
    if "steam://" in joined or "-applaunch" in joined or "rungameid" in joined:
        return True
    first = Path(str(args[0])).name.casefold()
    if first in {"steam", "steam.sh"}:
        return True
    if first == "flatpak" and any("steam" in str(part).casefold() for part in args):
        return True
    if first == "xdg-open" and len(args) > 1 and "steam://" in str(args[1]).casefold():
        return True
    return False


# ---------------------------------------------------------------------------
# Gamescope presets and MangoHud support (1.7.2)
# ---------------------------------------------------------------------------

GAMESCOPE_PRESETS = {
    "deck": {
        "label": "Steam Deck",
        "args": ["-W", "1280", "-H", "800", "-w", "1280", "-h", "800", "-F", "fsr", "--fsr-sharpness", "2"],
    },
    "deck_hd": {
        "label": "Steam Deck (HD)",
        "args": ["-W", "1280", "-H", "800", "-w", "1920", "-h", "1080", "-F", "fsr", "--fsr-sharpness", "2"],
    },
    "1080p": {
        "label": "1080p Full HD",
        "args": ["-W", "1920", "-H", "1080", "-w", "1920", "-h", "1080", "-F", "fsr", "--fsr-sharpness", "2"],
    },
    "1440p": {
        "label": "1440p QHD",
        "args": ["-W", "2560", "-H", "1440", "-w", "2560", "-h", "1440", "-F", "fsr", "--fsr-sharpness", "2"],
    },
    "4k": {
        "label": "4K UHD",
        "args": ["-W", "3840", "-H", "2160", "-w", "3840", "-h", "2160", "-F", "fsr", "--fsr-sharpness", "2"],
    },
    "integer": {
        "label": "Integer Scale",
        "args": ["-F", "integer"],
    },
    "stretch": {
        "label": "Stretch to Fit",
        "args": ["-F", "stretch"],
    },
    "borderless": {
        "label": "Borderless Window",
        "args": ["-b"],
    },
}


def _extra_args_list(extra):
    """Raw gamescope extras as one argv entry per argument.

    A saved preset (or a caller) can hold ``extra_args`` as a list *or* as one
    string; iterating a string would emit one entry per character, so a string is
    split on whitespace (matching Rust ``split_whitespace``). ``--`` is dropped
    because gamescope stops parsing there and everything after it would become
    the nested command's argv instead of gamescope's.
    """
    if isinstance(extra, str):
        parts = extra.split()
    elif isinstance(extra, (list, tuple)):
        parts = [item.strip() for item in extra if isinstance(item, str)]
    else:
        return []
    return [part for part in parts if part and part != "--"]


def _custom_preset_args(preset):
    """Build gamescope args from a user-defined preset dict (1.8.0).

    Mirrors the stock preset vocabulary: outer/inner resolution, refresh,
    one scaling mode (integer > stretch > fsr), borderless, plus raw extra args.
    """
    args = []
    try:
        width = int(preset.get("width") or 0)
        height = int(preset.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    if width > 0 and height > 0:
        args += ["-W", str(width), "-H", str(height)]
        try:
            inner_w = int(preset.get("inner_width") or 0)
            inner_h = int(preset.get("inner_height") or 0)
        except (TypeError, ValueError):
            inner_w = inner_h = 0
        if inner_w > 0 and inner_h > 0:
            args += ["-w", str(inner_w), "-h", str(inner_h)]
    try:
        refresh = int(preset.get("refresh") or 0)
    except (TypeError, ValueError):
        refresh = 0
    if refresh > 0:
        args += ["-r", str(refresh)]
    if preset.get("integer"):
        args += ["-F", "integer"]
    elif preset.get("stretch"):
        args += ["-F", "stretch"]
    elif preset.get("fsr"):
        args += ["-F", "fsr"]
        try:
            sharpness = int(preset.get("fsr_sharpness") or 2)
        except (TypeError, ValueError):
            sharpness = 2
        args += ["--fsr-sharpness", str(max(0, min(5, sharpness)))]
    if preset.get("borderless"):
        args += ["-b"]
    # gamescope stops parsing at the first "--". A preset that includes one
    # would make the emulator argv the nested command's arguments.
    args.extend(_extra_args_list(preset.get("extra_args")))
    return args


def get_gamescope_preset(name, custom_presets=None):
    """Return the preset dict for *name*, or None if not found.

    Custom presets (settings.gamescope_custom_presets) win over the stock
    eight when names collide; stock lookups stay case-insensitive.
    """
    if not name:
        return None
    key = str(name).strip().casefold()
    for preset in custom_presets or []:
        if isinstance(preset, dict) and str(preset.get("name", "")).strip().casefold() == key:
            return {"label": str(preset.get("name") or key), "args": _custom_preset_args(preset), "custom": True}
    preset = GAMESCOPE_PRESETS.get(str(name).strip().lower())
    return dict(preset, custom=False) if preset else None


def list_gamescope_presets(custom_presets=None):
    """Return a list of [name, label] pairs for all presets (JSON-serializable)."""
    items = [[name, preset["label"]] for name, preset in GAMESCOPE_PRESETS.items()]
    for preset in custom_presets or []:
        if isinstance(preset, dict) and str(preset.get("name", "")).strip():
            items.append([str(preset["name"]).strip(), f"{preset['name'].strip()} (custom)"])
    return items


def merge_gamescope_preset(name, extra_args=None, custom_presets=None):
    """Return gamescope args for a preset, merged with any extra args.

    Returns an empty list if the preset is not found.
    """
    preset = get_gamescope_preset(name, custom_presets=custom_presets)
    if not preset:
        return []
    args = list(preset.get("args", []))
    args.extend(_extra_args_list(extra_args))
    return args


_SECRET_ENV_MARKERS = (
    "TOKEN", "PASSWORD", "PASSWD", "SECRET", "API_KEY", "ACCESS_KEY",
    "PRIVATE_KEY", "CREDENTIAL", "COOKIE", "AUTH", "WEBHOOK",
    "OPENBOX_", "RETROACHIEVEMENTS_", "EMUMOVIES_", "GITHUB_", "STRIPE_",
    "IGDB_", "GAMEYFIN_", "SCREENSCRAPER_", "STEAMGRIDDB_",
)
# `AUTH` and `COOKIE` also appear in session plumbing variables that carry no
# OpenBox credential of their own; dropping XAUTHORITY/ICEAUTHORITY/PULSE_COOKIE
# breaks X11/XWayland windows and PulseAudio/PipeWire audio on Linux.
_SECRET_ENV_KEEP = frozenset({
    "SSH_AUTH_SOCK",
    "XAUTHORITY",
    "ICEAUTHORITY",
    "PULSE_COOKIE",
})


def _strip_secret_env(env: dict) -> None:
    """Drop OpenBox credential variables before they are copied into a game."""
    for key in list(env):
        upper = key.upper()
        if upper in _SECRET_ENV_KEEP:
            continue
        if any(marker in upper for marker in _SECRET_ENV_MARKERS):
            env.pop(key, None)


def scrubbed_env(env=None):
    """Return a copy of *env* (default: ``os.environ``) without credentials.

    Launched games and emulators must never inherit ``OPENBOX_TOKEN`` or provider
    secrets, so their spawn sites pass this instead of the launcher environment.
    """
    base = dict(env if env is not None else os.environ)
    _strip_secret_env(base)
    return base


def apply_mangohud_env(env=None, enabled=False):
    """Return a copy of *env* with MangoHud enabled or disabled.

    When enabled, sets MANGOHUD=1 and MANGOHUD_CONFIG=font_size=24,no_display.
    When disabled, removes both keys.
    """
    base = scrubbed_env(env)
    if enabled:
        base["MANGOHUD"] = "1"
        base["MANGOHUD_CONFIG"] = "font_size=24,no_display"
    else:
        base.pop("MANGOHUD", None)
        base.pop("MANGOHUD_CONFIG", None)
    return base


def is_mangohud_available(which=None):
    """Check if MangoHud is installed and on PATH."""
    finder = which or shutil.which
    return finder("mangohud") is not None
