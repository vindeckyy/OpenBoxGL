#!/usr/bin/env python3
"""Local-first Linux game library and launcher. Independent open-source software not affiliated with LaunchBox or Unbroken Software, LLC.

Shared core for the web server and native host: data paths, state store, launch commands, profile discovery.
"""

import logging
import os
import shutil
import sys
from pathlib import Path

# pkg/ and handlers/ live one level up; app/ modules resolve via the script dir.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from archives import extract_game
from pkg.parity.parity_import import EXTENSIONS_EXTRA, PLATFORM_BY_EXTENSION_EXTRA
from pkg.parity.parity_emulator_defs import build_platform_by_extension, register_import_snapshot as _register_import_snapshot, resolve_launch
from pkg.platform_compat import IS_WINDOWS, join_command, python_command, resolved_data_dir, split_command
from state_store import JsonStateStore, normalize_game_ids_in_place

CUSTOM_DATA_DIR = os.environ.get("OPENBOX_DATA_DIR")
APP_DIR = resolved_data_dir()
DATA = APP_DIR / "library.json"
LEGACY_DATA = (Path(os.environ.get("USERPROFILE") or os.path.expanduser("~")) / ".local" / "share" / "launchbox-linux" / "library.json")
if not CUSTOM_DATA_DIR and not DATA.exists() and LEGACY_DATA.is_file():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    # The legacy import is the one write where a torn copy is unrecoverable:
    # the partial file then exists, so the copy is never retried and every
    # later load fails on the truncated JSON. Copy through a temp file, publish
    # atomically, and give it the owner-only mode every other state write uses.
    from backend_io import atomic_copy_stream

    try:
        with LEGACY_DATA.open("rb") as legacy:
            atomic_copy_stream(legacy, DATA, mode=0o600)
    except OSError:
        # A failed import must not take the whole app down: the legacy file is
        # untouched, so the user can fix the cause and relaunch.
        logging.getLogger("openbox.state").warning(
            "Could not import the legacy library from %s.", LEGACY_DATA
        )

STATE_STORE = JsonStateStore(DATA)

_BASE_EXTENSIONS = {".sh", ".appimage", ".exe", ".bat", ".cmd", ".lnk", ".iso", ".rom", ".nes", ".sfc", ".smc", ".gba", ".gb", ".gbc", ".zip", ".7z", ".rar"} | EXTENSIONS_EXTRA


def _build_platform_by_extension():
    return {
        ".nes": "NES", ".sfc": "SNES", ".smc": "SNES", ".gba": "Game Boy Advance",
        ".gb": "Game Boy", ".gbc": "Game Boy Color", ".iso": "Disc image",
        **build_platform_by_extension(),
        **PLATFORM_BY_EXTENSION_EXTRA,
    }


def _build_extensions():
    """Extensions the folder scan looks for, unioned with what definitions declare.

    A static list silently excluded every extension an emulator definition
    claims but the list predates -- .nca, .xiso, .img, .bin and .scummvm all
    ship in the bundled set and were therefore unscannable. An installed pack
    shipping a new extension had the same problem. The base list is kept for
    launchers, scripts and archives that have no definition, so it is still the
    floor; the registry only widens it.
    """
    # build_platform_by_extension already returns dotted keys; definitions may
    # spell them either way, so normalize rather than assume.
    return _BASE_EXTENSIONS | {
        ext if ext.startswith(".") else f".{ext}" for ext in build_platform_by_extension()
    }


# openbox owns these, so it registers here rather than in the registry module,
# which cannot import it back without a cycle. Registering keeps the
# install/rollback path able to refresh them in place once definitions change.
PLATFORM_BY_EXTENSION = _build_platform_by_extension()
EXTENSIONS = _build_extensions()
_register_import_snapshot("openbox", "PLATFORM_BY_EXTENSION", _build_platform_by_extension)
_register_import_snapshot("openbox", "EXTENSIONS", _build_extensions)

# Development-only screenshot fixtures must never ship in user libraries.
DEMO_PATH_MARKERS = ("/tmp/openbox-screenshots/",)


def is_demo_game(game):
    if not isinstance(game, dict):
        return False
    if game.get("demo"):
        return True
    path = str(game.get("path", ""))
    return any(marker in path for marker in DEMO_PATH_MARKERS)


def purge_demo_games(state):
    games = state.get("games", [])
    if not isinstance(games, list):
        return 0
    kept = [game for game in games if not is_demo_game(game)]
    removed = len(games) - len(kept)
    if removed:
        state["games"] = kept
    return removed


def load_state():
    return STATE_STORE.load()


def load_state_readonly():
    """Return the cached state without copying. Callers must not mutate the result."""
    return STATE_STORE.load_readonly()


def save_state(state):
    return STATE_STORE.save(state)


def local_only_mutation(mutator):
    """Mark an internal mutator that cannot change shared catalog fields.

    The transaction hook journals the explicit shared catalog allowlist.  A
    caller that only changes local state (for example a favorite toggle) can
    opt out of taking detached before/after catalog snapshots.  The marker is
    deliberately attached to the callback rather than made a store-wide
    switch, so ordinary mutators retain the default journal behavior.
    """
    mutator._openbox_catalog_unchanged = True
    return mutator


def _sync_wrapped_mutator(mutator):
    """Attach catalog recording to every canonical state transaction.

    Recording runs when either remote sync is opted in (``sync_enabled``) or
    the local-only journal is on (``journal_enabled``, default).  Journal mode
    records the same validated events without any transport folder; the
    ``sync_enabled`` predicate itself stays sync-only so the remote sync
    routes remain opt-in.
    """
    def wrapped(state):
        from pkg.parity.parity_library_sync import (
            SyncValidationError,
            bootstrap_local_catalog,
            capture_sync_snapshot,
            journal_enabled,
            record_local_changes,
            set_sync_error,
            sync_enabled,
        )

        before_enabled = sync_enabled(state) or journal_enabled(state)
        catalog_unchanged = bool(getattr(mutator, "_openbox_catalog_unchanged", False))
        before = capture_sync_snapshot(state) if before_enabled and not catalog_unchanged else None
        result = mutator(state)
        # Hooks run before the store's post-write normalization; give new games their
        # canonical identity first so recording never drops the transaction (RC-04).
        normalize_game_ids_in_place(state)
        metadata = state.get("library_sync")
        suppress = isinstance(metadata, dict) and bool(metadata.pop("_suppress_local_recording", False))
        recording = sync_enabled(state) or journal_enabled(state)
        if recording and not before_enabled:
            bootstrap_local_catalog(state)
        elif before is not None and not suppress:
            try:
                # Compare another catalog-only projection.  Passing the full
                # state here would rebuild the allowlisted catalog for every
                # nested field in every game, even for local-only writes.
                after = capture_sync_snapshot(state)
                record_local_changes(state, before, after)
            except SyncValidationError as error:
                # A bad/ambiguous sync identity must never reject the user's
                # local mutation.  Preserve the committed data and expose a
                # durable error requiring sync metadata repair.
                code = "SYNC_IDENTITY_AMBIGUOUS" if "Duplicate local sync identity" in str(error) else "SYNC_METADATA_INVALID"
                set_sync_error(state, error, code=code)
        if recording:
            from pkg.parity.parity_time_machine import maybe_compact_journal

            maybe_compact_journal(state)
        return result

    return wrapped


def _library_event_snapshot(state=None):
    """Snapshot the library for plugin game_added/removed/updated diffs.

    ``state`` is the in-transaction state when the caller already holds it;
    without it the snapshot is read from the store. Returns None when the state
    cannot be read; the diff is then skipped. The import is local: plugins.py
    must stay importable without openbox.
    """
    try:
        from plugins import snapshot_library
        return snapshot_library(state if state is not None else load_state_readonly())
    except Exception:
        return None


def _snapshot_before(mutator, captured):
    """Wrap *mutator* so the pre-transaction library is captured under the lock.

    The snapshot has to come from the state handed to the mutator, not from a
    read taken before the transaction: two concurrent writers both read the
    same "before" outside the lock and then each diffed it against its own
    committed "after", so the same game_added/game_updated/game_removed events
    were emitted twice.
    """
    def capturing(state):
        captured["before"] = _library_event_snapshot(state)
        return mutator(state)

    # The local-only marker is read off the wrapped callable by
    # _sync_wrapped_mutator; keep the caller's opt-out intact.
    if getattr(mutator, "_openbox_catalog_unchanged", False):
        capturing._openbox_catalog_unchanged = True
    return capturing


def _emit_library_diff(before, after_state=None):
    """Emit plugin lifecycle events for games added/removed/updated.

    Runs after the transaction commits — never inside the state lock — and
    never raises: event fan-out must not break the mutation that triggered it.
    ``after_state`` is the committed state when the caller has it.
    """
    if before is None:
        return
    try:
        from plugins import emit_library_diff
        after = _library_event_snapshot(after_state)
        emit_library_diff(DATA.parent / "plugins", before, after)
    except Exception:
        logging.getLogger("openbox.state").exception("Plugin library diff failed")


def update_state(mutator):
    """Apply one state mutation under the cross-process transaction lock."""
    captured = {}
    wrapped = _sync_wrapped_mutator(_snapshot_before(mutator, captured))
    if isinstance(STATE_STORE, JsonStateStore):
        committed = STATE_STORE.update(wrapped, isolate=False)
    # Keep lightweight test doubles and embedding adapters compatible with the
    # original one-argument store protocol.
    else:
        committed = STATE_STORE.update(wrapped)
    _emit_library_diff(captured.get("before"), committed if isinstance(committed, dict) else None)
    return committed


def update_state_with_result(mutator):
    """Apply a mutation and return both the committed state and callback result."""
    captured = {}
    wrapped = _sync_wrapped_mutator(_snapshot_before(mutator, captured))
    if isinstance(STATE_STORE, JsonStateStore):
        result = STATE_STORE.update_with_result(wrapped, isolate=False)
    else:
        result = STATE_STORE.update_with_result(wrapped)
    committed = result[0] if isinstance(result, tuple) and result else None
    _emit_library_diff(captured.get("before"), committed if isinstance(committed, dict) else None)
    return result


def recover_state():
    return STATE_STORE.recover()


def discover_profiles(which=shutil.which):
    from pkg.parity.parity_emulator_defs import _registry, build_adapter_argv, detect_adapter_prefix

    profiles = {}
    for platform, adapters in _registry()["by_platform"].items():
        for adapter in adapters:
            prefix = detect_adapter_prefix(adapter, which=which)
            if not prefix:
                continue
            try:
                command = build_adapter_argv(
                    adapter,
                    {"name": adapter["label"]},
                    "{path}",
                    prefix=prefix,
                    which=which,
                )
            except FileNotFoundError:
                continue
            profiles.setdefault(platform, join_command(command))
            break
    candidates = {"DOSBox": ("dosbox", "dosbox {path}")}
    if os.name != "nt":
        candidates["Windows"] = ("wine", "wine {path}")
    for platform, (binary, command) in candidates.items():
        if which(binary):
            profiles.setdefault(platform, command)
    return profiles


def build_launch(game, profiles, state=None):
    path = game.get("path", "")
    if not path:
        raise ValueError(f"{game.get('name', 'This game')} has no launch path.")
    if not Path(path).exists():
        raise FileNotFoundError(f"The configured path no longer exists:\n{path}")
    launch_path = (
        str(extract_game(path, DATA.parent / "cache/archives", game.get("archive_member", "")))
        if game.get("extract_archive")
        else path
    )
    launch_game = dict(game)
    launch_game["path"] = launch_path
    resolved = resolve_launch(
        launch_game, profiles, which=shutil.which, data_dir=str(DATA.parent), state=state
    )
    for warning in resolved.get("warnings") or []:
        logging.getLogger("openbox").warning("Emulator settings: %s", warning)
    return resolved["args"], resolved["cwd"]


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        assert {"games", "profiles", "history"} <= load_state().keys()
        assert "{path}" in "retroarch -L core.so {path}"
        assert split_command("retroarch -L core.so {path}")[-1] == "{path}"
        if os.name == "nt":
            assert discover_profiles(lambda binary: f"C:\\tools\\{binary}.exe" if binary == "dosbox" else None) == {"DOSBox": "dosbox {path}"}
        else:
            assert discover_profiles(lambda binary: f"/usr/bin/{binary}" if binary == "wine" else None) == {"Windows": "wine {path}"}
        try:
            build_launch({"name": "Missing", "path": ""}, {})
        except ValueError:
            pass
        else:
            raise AssertionError("empty paths must not launch")
        print("openbox self-test: ok")
    elif "--help" in sys.argv or "-h" in sys.argv:
        print("openbox.py is a core library module providing shared state, launch commands, and path utilities.")
        print(f"To run the OpenBox web server: {python_command()} web_app.py")
        if IS_WINDOWS:
            print("To run tests: python -B scripts\\run_windows_tests.py")
        else:
            print("To run tests: ./scripts/run_all_tests.sh or make check")
        sys.exit(0)
    else:
        # Only the self-test above runs this module directly.
        sys.stderr.write("openbox.py is a library module. Run web_app.py or the native host.\n")
        sys.exit(1)
