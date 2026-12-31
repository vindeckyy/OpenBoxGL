"""Game launch lifecycle, process supervision, and session tracking."""

import copy
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

from automation import build_event
from api_errors import Conflict
from pkg.state.machines import SESSION_ABANDONED, SESSION_ACTIVE
from pkg.state.registry import EVENT_SEQUENCE, PENDING_LAUNCHES, PROCESS_LOCK, PROCESSES, RUNNING, SESSION_EVENTS  # noqa: F401
from pkg.platform_compat import (
    IS_LINUX,
    is_executable,
    launch_kwargs,
    process_alive,
    process_command_line,
    process_group_id,
    process_start_token,
    split_command,
    suspend_process_tree,
    resume_process_tree,
    terminate_process_tree,
)
from backend_io import contained_path
from catalog import apply_progress_automation, progress_suggest_due
from openbox import DATA, build_launch, load_state, update_state
from pkg.parity.parity_gamescope import is_gamescope_guest, is_steam_launch, mark_process_windows, steam_game_id_for, apply_mangohud_env, merge_gamescope_preset, should_nest_gamescope
from pkg.parity.parity_integrations import auto_attach_obs_recording
from pkg.parity.parity_perf import apply_perf_profile, effective_profile_name, restore_perf_profile
from pkg.parity.parity_resume import (
    cleanup_aborted_staging,
    collect_resume_state,
    inject_resume_args,
    peek_armed_launch,
)
from pkg.parity.parity_saves import enforce_backup_limit
from pkg.parity.parity_tracking import close_store_client, wait_for_exit
from plugins import emit_plugin_event, run_plugins
from saves import backup_saves

LOGGER = logging.getLogger("openbox")

#: How long a session restart waits for a backup-on-close to release the game.
RESTART_SAVE_OP_GRACE_SECONDS = 60.0

_OBS_REPLAY_LOCK = threading.RLock()
_OBS_REPLAY_SESSIONS = 0
_OBS_REPLAY_OWNED = False


def _nonnegative_int(value):
    """``int(value)`` clamped at zero, for counters a hand-edited library can corrupt."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _apply_mangohud_from_state(state):
    """Return an env dict with MangoHud enabled if the setting is on (1.7.2)."""
    settings = state.get("settings", {}) if isinstance(state, dict) else {}
    return apply_mangohud_env(enabled=bool(settings.get("mangohud_enabled", False)))


def _apply_launch_env(base_env, game):
    """Overlay per-game ``launch_env`` overrides onto the launch environment (1.12.0).

    Values come from ``_clean_launch_env`` at save time; anything malformed in
    older state is skipped rather than breaking the launch.
    """
    overrides = game.get("launch_env") if isinstance(game, dict) else None
    if not isinstance(overrides, dict) or not overrides:
        return base_env
    env = dict(base_env)
    for key, value in overrides.items():
        key = str(key)
        if not key or "=" in key:
            continue
        env[key] = "" if value is None else str(value)
    return env


def _apply_gamescope_preset_from_state(state, game, args):
    """Wrap *args* with gamescope when a preset is set and nesting is safe (1.7.2).

    A per-game ``gamescope_preset`` field (1.8.0) wins over the global setting;
    custom presets from ``settings.gamescope_custom_presets`` (1.8.0) resolve
    first and may shadow stock names.  When already inside a gamescope guest
    session the preset is skipped to avoid nested gamescope.
    """
    if not args:
        return args
    if not IS_LINUX:
        return args
    settings = state.get("settings", {}) if isinstance(state, dict) else {}
    custom_presets = settings.get("gamescope_custom_presets") or []
    preset = str(game.get("gamescope_preset") or "").strip() if isinstance(game, dict) else ""
    if not preset:
        preset = str(settings.get("gamescope_preset", "")).strip()
    if not preset:
        return args
    if not should_nest_gamescope(force="--game-mode" in sys.argv):
        return args
    gs_args = merge_gamescope_preset(preset, custom_presets=custom_presets)
    if not gs_args:
        return args
    return ["gamescope"] + gs_args + ["--"] + list(args)


def _ns(name, default):
    mod = sys.modules.get("webapp_state")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    from pkg.state._deps import get
    return get(name, default)


def _toggle_obs_replay(settings):
    """Acquire one session's use of the OBS replay buffer.

    A buffer may already be running before OpenBox starts.  Keep a small
    process-local ownership count so overlapping sessions do not toggle it
    off underneath each other, and never stop a buffer OpenBox did not start.
    """
    global _OBS_REPLAY_SESSIONS, _OBS_REPLAY_OWNED
    result = {"armed": False, "owned": False}
    if not isinstance(settings, dict) or not settings.get("obs_replay_enabled"):
        return result
    try:
        from pkg.parity.parity_obs_bridge import arm_replay_buffer

        with _OBS_REPLAY_LOCK:
            if _OBS_REPLAY_SESSIONS:
                _OBS_REPLAY_SESSIONS += 1
                return {"armed": True, "owned": False, "shared": True}
            armed = arm_replay_buffer(settings)
            if not isinstance(armed, dict) or not armed.get("armed"):
                return result
            _OBS_REPLAY_SESSIONS = 1
            _OBS_REPLAY_OWNED = bool(armed.get("owned"))
            return {
                "armed": True,
                "owned": bool(armed.get("owned")),
                "shared": False,
            }
    except Exception:
        LOGGER.info("OBS replay buffer is unavailable", exc_info=True)
        return result


def _release_obs_replay(settings, *, owned=False):
    """Release a session and stop OBS only after the final owned session."""
    global _OBS_REPLAY_SESSIONS, _OBS_REPLAY_OWNED
    with _OBS_REPLAY_LOCK:
        if _OBS_REPLAY_SESSIONS:
            _OBS_REPLAY_SESSIONS -= 1
        should_stop = _OBS_REPLAY_SESSIONS == 0 and (_OBS_REPLAY_OWNED or owned)
        if _OBS_REPLAY_SESSIONS > 0:
            return False
        was_owned = _OBS_REPLAY_OWNED or owned
        _OBS_REPLAY_OWNED = False
        if not should_stop:
            return False
        # Keep acquisition serialized through the actual OBS stop.  Releasing
        # this lock before the websocket call lets a new session acquire the
        # still-running buffer and then have this teardown stop it underneath
        # the newcomer.
        try:
            from pkg.parity.parity_obs_bridge import disarm_replay_buffer

            disarm_replay_buffer(settings)
        except Exception:
            LOGGER.info("Could not stop the OpenBox-owned OBS replay buffer", exc_info=True)
        return was_owned


def _read_proc_start_time(pid):
    """Read an opaque process start marker for a PID."""
    return process_start_token(pid)


def _read_proc_cmdline(pid):
    """Read a short command fingerprint for a PID."""
    return process_command_line(pid)


def _verify_process_identity(session):
    """Check if a persisted session's process is still the same one."""
    read_start = _ns("_read_proc_start_time", _read_proc_start_time)
    read_cmd = _ns("_read_proc_cmdline", _read_proc_cmdline)
    pid = session.get('pid')
    if not pid:
        return False
    # Check PID exists without signalling it (os.kill(pid, 0) is a terminate
    # call on Windows, not a probe).
    if not process_alive(pid):
        return False
    # Verify start time matches
    current_start = read_start(pid)
    stored_start = session.get("proc_start_time")
    # A missing marker is not a match. Both sides empty used to accept any
    # live PID, and a later stop would signal that process.
    if not current_start or not stored_start or current_start != stored_start:
        return False
    current_cmd = read_cmd(pid)
    stored_cmd = str(session.get("command_fingerprint") or "")
    if not current_cmd or not stored_cmd or current_cmd != stored_cmd:
        return False
    return True


def reconcile_sessions_on_startup(state):
    """Called once during server startup to handle sessions from previous run."""
    verify_fn = _ns("_verify_process_identity", _verify_process_identity)
    sessions = state.get('active_sessions', [])
    reattached = []
    abandoned = []
    for session in sessions:
        if verify_fn(session):
            # Reattach: start a watcher thread for this process
            reattached.append(session)
        else:
            # Mark abandoned — DON'T kill the PID
            session['status'] = SESSION_ABANDONED
            abandoned.append(session)
    # Update state: keep reattached + abandoned (abandoned shown in UI)
    state['active_sessions'] = reattached + abandoned
    return reattached, abandoned


class _ReattachedProcess:
    """Process-like view for a verified process from a previous server run."""

    def __init__(self, session):
        self.pid = int(session["pid"])
        self.pgid = int(session.get("pgid") or self.pid)
        self._identity = {
            "pid": self.pid,
            "proc_start_time": session.get("proc_start_time"),
            "command_fingerprint": session.get("command_fingerprint", ""),
        }

    def poll(self):
        verify_fn = _ns("_verify_process_identity", _verify_process_identity)
        return None if verify_fn(self._identity) else 0

    def wait(self):
        while self.poll() is None:
            time.sleep(1.0)
        return 0


class _ReattachedLease:
    """Restore a performance profile once when a reattached session ends."""

    def __init__(self, profile_name):
        self.profile_name = str(profile_name or "").strip()
        self._restored = False
        self._lock = threading.Lock()

    def restore(self):
        load_fn = _ns("load_state", load_state)
        rest_perf = _ns("restore_perf_profile", restore_perf_profile)
        with self._lock:
            if self._restored:
                return
            self._restored = True
        if self.profile_name:
            rest_perf(self.profile_name, load_fn())


def _stable_id_match(game, stable_id):
    """True when the game's current or legacy stable id equals stable_id."""
    aliases = game.get("legacy_game_ids", [])
    return (
        str(game.get("game_id") or "") == stable_id
        or isinstance(aliases, list) and stable_id in {str(value) for value in aliases}
    )


def _match_storefront_ids(games, identity):
    """Return the first game whose storefront id matches, else None."""
    for key in ("gameyfin_id", "steam_app_id", "heroic_app_id", "lutris_id"):
        value = str(identity.get(key) or "").strip()
        if not value:
            continue
        for game in games:
            if str(game.get(key) or "").strip() == value:
                return game
    return None


def _match_path_and_name(games, path, name):
    """Match by path, preferring an exact name when both are given."""
    if path:
        matches = [game for game in games if str(game.get("path", "")) == path]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and name:
            by_name = [game for game in matches if str(game.get("name", "")) == name]
            if len(by_name) == 1:
                return by_name[0]
    return None


def _match_fallback_index(games, fallback_index, name, path):
    """Resolve by array index with name/path sanity checks, else None.

    A negative index is rejected explicitly, and the bounds check happens before
    the lookup. ``games[-1]`` is the *last* game in Python -- not an IndexError --
    so the ``except (IndexError, TypeError, ValueError)`` this function used to
    rely on could never catch the "not found" sentinel. With a deleted game, the
    deleted game has no name and no path, so the name/path sanity check below
    passed unconditionally and returned ``games[-1]``; the caller then wrote the
    session's playtime onto whichever game happened to be last in the library.

    Callers pass ``None`` for "not found" now, but sessions persisted by an older
    build still carry ``-1``, so the guard belongs here rather than at the call
    sites.
    """
    if fallback_index is None or isinstance(fallback_index, bool):
        return None
    try:
        index = int(fallback_index)
    except (TypeError, ValueError):
        return None
    if index < 0 or index >= len(games):
        return None
    candidate = games[index]
    candidate_name = str(candidate.get("name", ""))
    candidate_path = str(candidate.get("path", ""))
    if (not name and not path) or candidate_name == name or candidate_path == path:
        return candidate
    return None


def resolve_library_game(state, identity, fallback_index=None):
    """Find a library game by stable ids/path, not a stale array index."""
    games = state.get("games") or []
    if not isinstance(identity, dict):
        identity = {}
    stable_game_id = str(identity.get("stable_game_id") or identity.get("game_id") or "").strip()
    if stable_game_id:
        for game in games:
            if _stable_id_match(game, stable_game_id):
                return game
    storefront_match = _match_storefront_ids(games, identity)
    if storefront_match is not None:
        return storefront_match
    path = str(identity.get("game_path") or identity.get("path") or "").strip()
    name = str(identity.get("game_name") or identity.get("name") or "").strip()
    path_match = _match_path_and_name(games, path, name)
    if path_match is not None:
        return path_match
    return _match_fallback_index(games, fallback_index, name, path)


def game_from_payload(state, payload):
    """Resolve additive stable IDs first, then retain the numeric frontend ID.

    A stable ID that matches nothing is an error, never a reason to fall back to
    ``id``: a client holding a stale game (deleted, trashed or synced away in
    another window) sends an index that now names a different game, and an edit
    would overwrite that game. A request that sends only ``id`` keeps its legacy
    meaning.
    """
    if not isinstance(payload, dict):
        raise ValueError("Request payload must be an object.")
    games = state.get("games", [])
    game = resolve_library_game(state, payload)
    if game is not None:
        return game
    if str(payload.get("game_id") or payload.get("stable_game_id") or "").strip():
        from api_errors import MissingGameError
        raise MissingGameError("Game not found")
    raw_id = payload.get("id")
    if raw_id is None:
        from api_errors import MissingGameError
        raise MissingGameError("Game not found")
    try:
        index = int(raw_id)
    except (TypeError, ValueError) as error:
        from api_errors import MissingGameError
        raise MissingGameError("Game not found") from error
    if index < 0 or index >= len(games):
        from api_errors import MissingGameError
        raise MissingGameError("Game not found")
    return games[index]


def game_from_query(state, query):
    payload = {"id": query.get("id", [None])[0]}
    if query.get("game_id", [""])[0]:
        payload["game_id"] = query["game_id"][0]
    return game_from_payload(state, payload)


def reattach_session(session, state=None):
    """Register a verified persisted session and resume normal lifecycle cleanup."""
    if not isinstance(session, dict):
        return False
    launch_id = str(session.get("launch_id") or "").strip()
    try:
        pid = int(session.get("pid"))
    except (TypeError, ValueError):
        return False
    if not launch_id or pid <= 0:
        return False

    load_fn = _ns("load_state", load_state)
    res_game = _ns("resolve_library_game", resolve_library_game)
    fin_sess = _ns("finish_session", finish_session)

    state = state or load_fn()
    stable_game_id = str(session.get("game_id") or "").strip()
    game = res_game(state, {"stable_game_id": stable_game_id})
    games = state.get("games", [])
    # ``None``, not ``-1``: "not found" must be a value that cannot index. See
    # _match_fallback_index -- a -1 here resolved to games[-1] and credited the
    # deleted session's playtime to the last game in the library.
    game_index = games.index(game) if game in games else None
    game = game or {}
    started_value = str(session.get("start_time") or "").strip()
    try:
        started = datetime.fromisoformat(started_value.replace("Z", "+00:00"))
        if started.tzinfo is not None:
            started = started.astimezone().replace(tzinfo=None)
    except ValueError:
        started = datetime.now()
    entry = {
        "launch_id": launch_id,
        "game_id": game_index,
        "stable_game_id": stable_game_id,
        "effective_profile": str(session.get("perf_profile") or ""),
        "game": game.get("name", "Unknown game"),
        "game_path": str(game.get("path", "")),
        "steam_app_id": str(game.get("steam_app_id") or ""),
        "heroic_app_id": str(game.get("heroic_app_id") or ""),
        "lutris_id": str(game.get("lutris_id") or ""),
        "gameyfin_id": str(game.get("gameyfin_id") or ""),
        "started": started.isoformat(timespec="seconds"),
        "pid": pid,
        "paused": False,
    }
    process = _ReattachedProcess(session)
    lease = _ReattachedLease(session.get("perf_profile", ""))
    with PROCESS_LOCK:
        RUNNING[launch_id] = entry
        PROCESSES[launch_id] = process
    threading.Thread(
        target=fin_sess,
        args=(launch_id, game_index, started, process, lease),
        daemon=True,
    ).start()
    return True


def _contained_launch_cwd(cwd, game):
    """True when a plugin-requested working directory stays inside the game or data directories."""
    data_parent = _ns("DATA", DATA).parent
    roots = [data_parent, data_parent / "cache" / "archives"]
    game_path = str(game.get("path") or "").strip()
    if game_path:
        roots.append(str(Path(game_path).expanduser().parent))
    try:
        contained_path(cwd, roots)
    except (OSError, ValueError):
        return False
    return True


def _resolve_start_game(state, index, stable_game_id):
    """Resolve the game to launch by stable id or index; returns (game, index)."""
    res_game = _ns("resolve_library_game", resolve_library_game)
    if stable_game_id:
        selected = res_game(state, {"stable_game_id": stable_game_id}, fallback_index=index)
        if selected is None:
            from api_errors import MissingGameError
            raise MissingGameError("Game not found")
        index = state["games"].index(selected)
    elif index is None or index < 0 or index >= len(state["games"]):
        from api_errors import MissingGameError
        raise MissingGameError("Game not found")
    return copy.deepcopy(state["games"][index]), index


def _terminate_owned_process(process):
    """End a launched or reattached process and its descendants."""
    if process is None:
        return
    pid = getattr(process, "pid", None)
    if not pid:
        return
    pgid = getattr(process, "pgid", None)
    terminate_process_tree(pid, force=False, pgid=pgid)


def _rollback_failed_launch(launch_id, process=None, stable_game_id=""):
    """Undo phases 5-7 after a post-spawn failure."""
    upd_st = _ns("update_state", update_state)
    _terminate_owned_process(process)
    with PROCESS_LOCK:
        RUNNING.pop(launch_id, None)
        PROCESSES.pop(launch_id, None)

    _release_pending_launch(stable_game_id, launch_id)

    def mutate(state):
        state["active_sessions"] = [
            item for item in state.get("active_sessions", [])
            if not isinstance(item, dict) or item.get("launch_id") != launch_id
        ]

    try:
        upd_st(mutate)
    except Exception:
        LOGGER.exception("Failed to clear persisted session %s during launch rollback", launch_id)


def _release_pending_launch(stable_game_id="", launch_id=""):
    """Release a launch reservation without touching state or process data."""
    stable_game_id = str(stable_game_id or "").strip()
    with PROCESS_LOCK:
        if stable_game_id:
            pending = PENDING_LAUNCHES.get(stable_game_id)
            if pending is None or (launch_id and pending.get("launch_id") != launch_id):
                return
            PENDING_LAUNCHES.pop(stable_game_id, None)
            return
        if launch_id:
            for key, pending in list(PENDING_LAUNCHES.items()):
                if pending.get("launch_id") == launch_id:
                    PENDING_LAUNCHES.pop(key, None)


def _reserve_launch(stable_game_id, launch_id, *, game_name="", profile=""):
    """Reserve one launch slot for a stable game ID atomically.

    The lock only protects the process registry. No state-store operation is
    performed while it is held, preserving the lock ordering in ADR-0007.
    """
    stable_game_id = str(stable_game_id or "").strip()
    if not stable_game_id:
        # State normalization assigns stable IDs. Keep compatibility with
        # callers that provide an unnormalized in-memory fixture; such a game
        # cannot participate in stable-ID deduplication.
        return
    with PROCESS_LOCK:
        # The session watcher owns cleanup.  A launcher wrapper can exit while
        # a configured child process/folder/process-name tracker is still
        # active, so Popen.poll() is not sufficient evidence that a launch is
        # complete.
        for running in RUNNING.values():
            if str(running.get("stable_game_id") or "").strip() == stable_game_id:
                raise Conflict(
                    "That game is already running.",
                    code="LAUNCH_ALREADY_ACTIVE",
                    detail={"stable_game_id": stable_game_id, "state": "running"},
                )
        pending = PENDING_LAUNCHES.get(stable_game_id)
        if pending is not None:
            raise Conflict(
                "That game is already launching.",
                code="LAUNCH_ALREADY_ACTIVE",
                detail={"stable_game_id": stable_game_id, "state": "pending"},
            )
        from pkg.state.registry import SAVE_OPERATIONS
        save_op = SAVE_OPERATIONS.get(stable_game_id)
        if save_op is not None and save_op.get("kind") in {"finalizing_backup", "restoring_saves"}:
            msg = (
                "Finishing backup for this game. Wait a moment or cancel the backup before launching."
                if save_op.get("kind") == "finalizing_backup"
                else "Save restore is in progress for this game."
            )
            raise Conflict(
                msg,
                code="SAVE_OPERATION_IN_PROGRESS",
                detail={
                    "kind": save_op.get("kind", ""),
                    "label": save_op.get("label", ""),
                    "job_ids": list(save_op.get("job_ids") or []),
                    "game_id": stable_game_id,
                    "launch_id": save_op.get("launch_id", ""),
                },
            )
        PENDING_LAUNCHES[stable_game_id] = {
            "launch_id": str(launch_id),
            "stable_game_id": stable_game_id,
            "game": str(game_name or "Untitled"),
            "profile": str(profile or ""),
        }


def _apply_plugin_emulator_launch(args, game):
    """Apply plugin-declared emulator settings to the launch command.

    Built-in emulator settings were already applied by ``_start_launch_command``.
    Plugin sections are additive: their args are inserted before the ROM token
    and their env values are merged into the launch environment. Failures log a
    warning and never block a launch.
    """
    command_text = " ".join(str(part) for part in args).casefold()
    emulator_id = ""
    if "mame" in command_text:
        emulator_id = "mame"
    elif "retroarch" in command_text or any(
        str(part).lower().endswith((".so", ".dylib", ".dll")) for part in args
    ):
        emulator_id = "retroarch"
    if not emulator_id:
        return list(args), {}
    try:
        from pkg.parity.parity_emulator_settings import apply_plugin_settings

        warnings = []
        updated, env = apply_plugin_settings(
            emulator_id,
            str(game.get("platform") or ""),
            args,
            load_state(),
            str(DATA.parent),
            warnings,
        )
        for warning in warnings:
            LOGGER.warning("Plugin emulator settings: %s", warning)
        return updated, env
    except (OSError, ValueError) as error:
        LOGGER.warning("Plugin emulator settings were not applied: %s", error)
        return list(args), {}


def _start_launch_command(game, profiles):
    """Build the launch argv and cwd, rejecting games that cannot run."""
    bld_launch = _ns("build_launch", build_launch)
    try:
        state = load_state()
    except (OSError, ValueError):
        state = None
    args, cwd = bld_launch(game, profiles, state=state)
    game_command = split_command(str(game.get("launch", "")) or "")
    profile_command = split_command(str(profiles.get(game.get("platform", ""), "")) or "")
    has_adapter = bool(str(game.get("emulator_adapter_id", "") or game.get("emulator_id", "")).strip())
    if (
        len(args) == 1
        and not game_command
        and not profile_command
        and not has_adapter
        and not is_executable(str(args[0]))
    ):
        raise ValueError(
            f"{game.get('name', 'This game')} has no launch command and its file is not executable. "
            "Set a launch command for the platform in Emulator profiles, or per-game in Edit game."
        )
    return args, cwd


def _apply_start_plugins(game, args, cwd):
    """Run the before_launch hook and enforce its response contract."""
    data_parent = _ns("DATA", DATA).parent
    run_pl = _ns("run_plugins", run_plugins)
    original_args, original_cwd = args, cwd
    if not os.environ.get("OPENBOX_SAFE_MODE"):
        result = run_pl(data_parent / "plugins", "before_launch", {"game": game, "args": args, "cwd": cwd})
        if not isinstance(result, dict):
            raise ValueError("A plugin returned an invalid launch response.")
        if result.get("cancel"):
            raise ValueError(str(result.get("error") or "Launch canceled by a plugin."))
        args, cwd = result.get("args"), result.get("cwd")
        # The hook may adjust arguments, but it must not swap the binary or
        # move the working directory outside the game or data directories.
        if (
            not isinstance(args, list) or not args
            or not all(isinstance(part, str) and part for part in args)
            or args[0] != original_args[0]
            or (cwd is not None and not isinstance(cwd, str))
            or (cwd is not None and not _contained_launch_cwd(cwd, game))
        ):
            LOGGER.warning(
                "Ignoring before_launch result from plugin hook: invalid args/cwd (requested args=%r, cwd=%r); using the original launch command",
                args, cwd,
            )
            args, cwd = original_args, original_cwd
    return args, cwd


def _validate_start_command(args, cwd):
    """Reject plugin-adjusted launch commands that are not usable."""
    if not isinstance(args, list) or not args or not all(isinstance(part, str) and part for part in args):
        raise ValueError("A plugin returned an invalid launch command.")
    if not isinstance(cwd, str) or not Path(cwd).is_dir():
        raise ValueError("A plugin returned an invalid working directory.")


def _make_start_mutator(stable_game_id, index, started, process, entry, missing, launch_id, effective_profile, resumed=False, replay_armed=False, replay_owned=False):
    """Build the state transaction that records a launched session."""
    res_game = _ns("resolve_library_game", resolve_library_game)
    read_start = _ns("_read_proc_start_time", _read_proc_start_time)
    read_cmd = _ns("_read_proc_cmdline", _read_proc_cmdline)

    def mutate(state):
        current = res_game(state, {"stable_game_id": stable_game_id}, fallback_index=index)
        if current is None:
            missing["value"] = True
            return
        current_index = next(
            (position for position, candidate in enumerate(state.get("games", [])) if candidate is current),
            index,
        )
        current["last_played"] = started.isoformat(timespec="seconds")
        # ``play_count`` can be null or a string in a hand-edited or imported
        # library; adding 1 to that raised inside the state transaction and took
        # the launch down with it.
        current["play_count"] = _nonnegative_int(current.get("play_count")) + 1
        first_play = state.get("settings", {}).get("progress_on_first_play", "Playing")
        allowed_progress = state.get("settings", {}).get("progress_values")
        if (
            not current.get("progress")
            and first_play
            and (not isinstance(allowed_progress, list) or first_play in allowed_progress)
        ):
            current["progress"] = first_play
        # F4a: one-time dismissible "Playing?" auto-suggest. Fires only when
        # the progress automation above would not have set a status, the
        # kill-switch setting is on, and this game was never prompted before.
        # The flag is marked at session start so the prompt can never repeat,
        # even if the user dismisses it without answering.
        suggest_fn = _ns("progress_suggest_due", progress_suggest_due)
        progress_suggest = suggest_fn(current, state.get("settings", {}))
        if progress_suggest:
            current["progress_suggested"] = True
        entry.update({
            "launch_id": launch_id,
            "game_id": current_index,
            "stable_game_id": stable_game_id,
            "effective_profile": effective_profile,
            "game": current.get("name", "Untitled"),
            "game_path": str(current.get("path", "")),
            "steam_app_id": str(current.get("steam_app_id") or ""),
            "heroic_app_id": str(current.get("heroic_app_id") or ""),
            "lutris_id": str(current.get("lutris_id") or ""),
            "gameyfin_id": str(current.get("gameyfin_id") or ""),
            "started": started.isoformat(timespec="seconds"),
            "pid": process.pid,
            "paused": False,
            "resumed_from_state": bool(resumed),
            "replay_buffer_armed": bool(replay_armed),
            "replay_buffer_owned": bool(replay_owned),
            "progress_suggest": progress_suggest,
        })

        pgid = process_group_id(process.pid)

        session_record = {
            "game_id": stable_game_id,
            "launch_id": launch_id,
            "pid": process.pid,
            "pgid": pgid,
            "proc_start_time": read_start(process.pid),
            "command_fingerprint": read_cmd(process.pid),
            "start_time": started.isoformat(timespec="seconds"),
            "perf_profile": effective_profile,
            "status": SESSION_ACTIVE
        }
        state.setdefault("active_sessions", []).append(session_record)

    return mutate


def _annotate_gamescope_start(args, game, process):
    """Tag the spawned process for gamescope guest mode when not a Steam launch."""
    if not IS_LINUX:
        return
    if is_gamescope_guest(force="--game-mode" in sys.argv) and not is_steam_launch(args):
        window_class = Path(str(args[0])).name if args else None
        threading.Thread(
            target=mark_process_windows,
            kwargs={
                "pid": process.pid,
                "app_id": steam_game_id_for(game),
                "window_name": game.get("name") or None,
                "window_class": window_class,
            },
            daemon=True,
        ).start()


def _publish_start_events(game, entry):
    """Emit the started session events for one launch."""
    from pkg.state.sse import _publish_session_event, session_event

    sess_ev = _ns("session_event", session_event)
    pub_sess_ev = _ns("_publish_session_event", _publish_session_event)

    sess_ev("started", entry["launch_id"], entry["game"])
    pub_sess_ev(build_event("session.started", {
        "launch_id": entry.get("launch_id", ""),
        "game_id": entry.get("stable_game_id", ""),
        "name": entry.get("game", "Untitled"),
        "platform": game.get("platform", ""),
        "started_at": entry.get("started", ""),
    }))


def start_game(index=None, stable_game_id="", resume=False, allow_stale=False, expected_capture_id=""):
    # Explicit launch phases: reserve the stable game ID before validation or
    # spawn, then release it on every failure path.
    load_fn = _ns("load_state", load_state)
    inj_resume = _ns("inject_resume_args", inject_resume_args)
    res_start = _ns("_resolve_start_game", _resolve_start_game)
    start_cmd = _ns("_start_launch_command", _start_launch_command)
    eff_prof_fn = _ns("effective_profile_name", effective_profile_name)
    app_perf = _ns("apply_perf_profile", apply_perf_profile)
    app_plug = _ns("_apply_start_plugins", _apply_start_plugins)
    val_cmd = _ns("_validate_start_command", _validate_start_command)
    upd_st = _ns("update_state", update_state)
    make_mut = _ns("_make_start_mutator", _make_start_mutator)
    ann_gs = _ns("_annotate_gamescope_start", _annotate_gamescope_start)
    pub_ev = _ns("_publish_start_events", _publish_start_events)
    fin_sess = _ns("finish_session", finish_session)
    reserve = _ns("_reserve_launch", _reserve_launch)
    release_pending = _ns("_release_pending_launch", _release_pending_launch)

    # Phase 1: Resolve the game by stable ID.
    state = load_fn()
    game, index = res_start(state, index, stable_game_id)
    stable_game_id = str(game.get("game_id") or stable_game_id)
    profiles = dict(state.get("profiles") or {})
    platform_settings = (state.get("settings") or {}).get("emulator_platform_settings", {})
    platform_override = platform_settings.get(str(game.get("platform", ""))) if isinstance(platform_settings, dict) else None
    extra_platform_args = []
    if isinstance(platform_override, dict):
        game = dict(game)
        if platform_override.get("adapter_id") and not (game.get("emulator_adapter_id") or game.get("emulator_id")):
            game["emulator_adapter_id"] = platform_override["adapter_id"]
        if platform_override.get("retroarch_core") and not game.get("retroarch_core"):
            game["retroarch_core"] = platform_override["retroarch_core"]
        extra_platform_args = split_command(str(platform_override.get("extra_args", "") or ""))
    selected_profile = str(game.get("launch_profile", "")).strip()
    if selected_profile and selected_profile in profiles:
        profiles = {game.get("platform", ""): profiles[selected_profile]}
    launch_id = secrets.token_urlsafe(8)
    reserve(
        stable_game_id,
        launch_id,
        game_name=game.get("name", "Untitled"),
        profile=game.get("launch_profile", ""),
    )
    lease = None
    process = None
    replay_info = {"armed": False, "owned": False}

    try:
        # Resolve and validate only after the reservation is held. This makes
        # rapid retries deterministic even when launch setup is slow.
        args, cwd = start_cmd(game, profiles)
        args, plugin_emulator_env = _apply_plugin_emulator_launch(args, game)
        if extra_platform_args:
            args = [*args, *extra_platform_args]
        # Quick Resume (T1 / Package B): arm state capture on clean starts and
        # revalidate + inject the stored state file under the launch reservation
        # before Gamescope or other wrappers run.
        args = inj_resume(
            game, args, profiles=profiles, settings=state.get("settings"),
            resume=resume, allow_stale=allow_stale,
            expected_capture_id=expected_capture_id,
            launch_id=launch_id,
            state_root=state,
            data_parent=_ns("DATA", DATA).parent,
        )
        # The revalidation happened here, under the launch reservation, so the
        # armed record holds the checkpoint that was actually loaded -- not a
        # caller's pre-lock read (PP-203).
        peek_armed = _ns("peek_armed_launch", peek_armed_launch)
        armed_launch = peek_armed(launch_id) if launch_id else None
        resume_applied = {
            "resume_state_file": str((armed_launch or {}).get("resumed_file") or ""),
            "resume_capture_id": str((armed_launch or {}).get("resumed_capture_id") or ""),
        }
        effective_profile = eff_prof_fn(game, state.get("profiles") or {})
        lease = app_perf(effective_profile, state)
        # Start the process (plugins + validation must succeed first).
        args, cwd = app_plug(game, args, cwd)
        # Apply gamescope preset if set and not already a gamescope guest (1.7.2).
        args = _apply_gamescope_preset_from_state(state, game, args)
        val_cmd(args, cwd)
        # Apply MangoHud env if enabled in settings (1.7.2).
        launch_env = _apply_mangohud_from_state(state)
        launch_env = _apply_launch_env(launch_env, game)
        launch_env.update(plugin_emulator_env)
        process = subprocess.Popen(args, cwd=cwd, env=launch_env, **launch_kwargs())
        started = datetime.now()
        replay_info = _toggle_obs_replay(state.get("settings", {}))
        if isinstance(replay_info, bool):
            replay_info = {"armed": replay_info, "owned": False}
        replay_armed = bool(replay_info.get("armed"))
        replay_owned = bool(replay_info.get("owned"))
        entry = {}
        missing = {"value": False}
        # Persist the active-session record.
        upd_st(make_mut(stable_game_id, index, started, process, entry, missing, launch_id, effective_profile, resumed=bool(resume), replay_armed=replay_armed, replay_owned=replay_owned))
        if missing["value"]:
            raise IndexError("Game was removed while it was launching")
        # Register the in-memory session and atomically hand the slot from
        # pending to running. No state-store lock is held here.
        with PROCESS_LOCK:
            RUNNING[launch_id] = entry
            PROCESSES[launch_id] = process
            PENDING_LAUNCHES.pop(stable_game_id, None)
        ann_gs(args, game, process)
        pub_ev(game, entry)
        threading.Thread(
            target=fin_sess,
            args=(launch_id, index, started, process, lease),
            daemon=True,
        ).start()
        entry.update(resume_applied)
        return dict(entry)
    except Exception:
        # Roll back post-spawn state, release any pending reservation, and
        # restore the performance lease.
        try:
            cleanup_aborted_staging(launch_id)
        except Exception:
            LOGGER.exception("Quick Resume staging cleanup failed for launch %s", launch_id)
        if process is not None:
            roll_back = _ns("_rollback_failed_launch", _rollback_failed_launch)
            roll_back(launch_id, process, stable_game_id)
        else:
            release_pending(stable_game_id, launch_id)
        if replay_info.get("armed"):
            _release_obs_replay(state.get("settings", {}), owned=bool(replay_info.get("owned")))
        if lease is not None:
            lease.restore()
        raise


def control_game_session(launch_id, action):
    from pkg.state.sse import session_event
    sess_ev = _ns("session_event", session_event)

    with PROCESS_LOCK:
        process = PROCESSES.get(launch_id)
        running = RUNNING.get(launch_id)
        if not process or not running or process.poll() is not None:
            raise ValueError("That game is no longer running.")
        process_group = process.pgid if isinstance(process, _ReattachedProcess) else process.pid
        try:
            if action == "pause":
                if not suspend_process_tree(process.pid, pgid=process_group):
                    raise ValueError("Could not signal the game process.")
                running["paused"] = True
            elif action == "resume":
                if not resume_process_tree(process.pid, pgid=process_group):
                    raise ValueError("Could not signal the game process.")
                running["paused"] = False
            elif action in {"stop", "restart", "kill"}:
                running["restart"] = action == "restart"
                if running.get("paused") and action != "kill":
                    resume_process_tree(process.pid, pgid=process_group)
                if not terminate_process_tree(process.pid, force=action == "kill", pgid=process_group):
                    raise ValueError("Could not signal the game process.")
            else:
                raise ValueError("Unknown session action.")
        except (ProcessLookupError, OSError) as error:
            raise ValueError("Could not signal the game process.") from error
        game = running["game"]
    if action in {"pause", "resume"}:
        sess_ev("paused" if action == "pause" else "resumed", launch_id, game)
    return {"ok": True, "action": action}


def _history_exit_code(value):
    """Coerce a stored exit code to ``int``.

    ``wait_for_exit`` returns a ``WaitResult`` namedtuple and rows shipped in
    1.10.0 persisted it raw — JSON-serialized as ``[code, timed_out]`` — so
    both the namedtuple and the legacy two-element list decode to element 0.
    """
    if isinstance(value, (list, tuple)) and value:
        value = value[0]
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _normalize_history_entries(history, games):
    """Normalize shipped history rows in place (additive migration).

    Legacy rows may carry ``exit_code`` as ``[code, timed_out]`` and lack
    ``game_id``; backfill the id only when the recorded name maps to exactly
    one library game so ambiguous names are never guessed.
    """
    names = {}
    for game in games or []:
        if not isinstance(game, dict):
            continue
        name = str(game.get("name") or "")
        game_id = str(game.get("game_id") or "")
        if name and game_id:
            names.setdefault(name, set()).add(game_id)
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        entry["exit_code"] = _history_exit_code(entry.get("exit_code"))
        if "game_id" not in entry:
            candidates = names.get(str(entry.get("game") or ""), set())
            if len(candidates) == 1:
                entry["game_id"] = next(iter(candidates))


def finish_session(launch_id, game_index, started, process, lease):
    from pkg.state.cache import STATE_LOCK
    from pkg.state.sse import _publish_session_event, session_event

    data_parent = _ns("DATA", DATA).parent
    state_lock = _ns("STATE_LOCK", STATE_LOCK)
    load_fn = _ns("load_state", load_state)
    upd_st = _ns("update_state", update_state)
    res_game = _ns("resolve_library_game", resolve_library_game)
    wait_exit = _ns("wait_for_exit", wait_for_exit)
    bk_saves = _ns("backup_saves", backup_saves)
    enf_limit = _ns("enforce_backup_limit", enforce_backup_limit)
    obs_rec = _ns("auto_attach_obs_recording", auto_attach_obs_recording)
    cls_store = _ns("close_store_client", close_store_client)
    run_pl = _ns("run_plugins", run_plugins)
    sess_ev = _ns("session_event", session_event)
    pub_sess_ev = _ns("_publish_session_event", _publish_session_event)
    start_fn = _ns("start_game", start_game)

    running = {}
    running_snapshot = {}
    identity = {}
    game_snapshot = {}
    game_name = "Untitled"
    exit_code = 0
    seconds = 1
    session = {}
    session_committed = False
    replay_released = {"done": False}
    failure = None
    settings = {}

    def _release_replay(running_row):
        """Release this session's OBS replay reference exactly once.

        The reference is taken at launch, so a failure before the normal
        release (a wait_for_exit error, a state read error) must not leak it:
        the refcount stays above zero and OBS never stops the buffer again.
        """
        if replay_released["done"] or not isinstance(running_row, dict):
            return
        if not running_row.get("replay_buffer_armed"):
            return
        replay_released["done"] = True
        try:
            _release_obs_replay(settings, owned=bool(running_row.get("replay_buffer_owned")))
        except Exception:  # noqa: BLE001 - bookkeeping must never break cleanup
            LOGGER.exception("Could not release the OBS replay buffer")

    try:
        with PROCESS_LOCK:
            running_snapshot = dict(RUNNING.get(launch_id, {}))
        identity = {
            "stable_game_id": running_snapshot.get("stable_game_id", ""),
            "game_path": running_snapshot.get("game_path", ""),
            "game_name": running_snapshot.get("game") or running_snapshot.get("game_name", ""),
            "steam_app_id": running_snapshot.get("steam_app_id", ""),
            "heroic_app_id": running_snapshot.get("heroic_app_id", ""),
            "lutris_id": running_snapshot.get("lutris_id", ""),
            "gameyfin_id": running_snapshot.get("gameyfin_id", ""),
        }
        state = load_fn()
        with state_lock:
            settings = copy.deepcopy(state.get("settings", {}))
            game = res_game(state, identity, fallback_index=game_index) or {}
            game_snapshot = copy.deepcopy(game)
            original_game_name = str(game_snapshot.get("name", "") or identity.get("game_name") or "Untitled")
        exit_code = wait_exit(process, game_snapshot, settings)
        seconds = max(1, int((datetime.now() - started).total_seconds()))
        _release_replay(running_snapshot)
        # The game can run for hours, and the user may have turned Save Vault,
        # on-close backups, or the recap off while it did. Re-read the settings
        # for the end-of-session decisions instead of reusing the launch-time
        # snapshot (the launch copy stays authoritative only for wait_exit).
        try:
            current_settings = load_fn().get("settings")
        except Exception:  # noqa: BLE001 - keep the launch snapshot on a bad read
            LOGGER.exception("Could not re-read settings at session end")
            current_settings = None
        if isinstance(current_settings, dict):
            settings = copy.deepcopy(current_settings)
        settled_timed_out_early = bool(exit_code[1]) if isinstance(exit_code, (list, tuple)) and len(exit_code) > 1 else False
        vault_outcome = {"status": "off", "job_id": None, "snapshot_id": None, "reason": "", "captured_at": None, "from_this_launch": False}
        zip_outcome = {"status": "off", "job_id": None, "snapshot_id": None, "backup": None, "reason": "", "captured_at": None, "from_this_launch": False}
        save_mgmt = settings.get("save_management_enabled", True) is not False
        want_zip = bool(save_mgmt and settings.get("backup_on_close"))
        want_vault = bool(save_mgmt and settings.get("save_vault_enabled", True) is not False and settings.get("save_vault_on_close"))
        if not save_mgmt:
            vault_outcome["reason"] = "Save management is turned off."
            zip_outcome["reason"] = "Save management is turned off."
        elif want_zip or want_vault:
            from pkg.state.registry import attach_save_op_job, release_save_op, try_reserve_save_op
            from pkg.state.sse import patch_session_recap_field

            gid_close = str(game_snapshot.get("game_id") or identity.get("stable_game_id") or "")
            history_on = settings.get("track_session_history", True) is not False
            # Re-resolve game by stable ID from fresh state and verify save_paths unchanged
            fresh_state = load_fn()
            close_identity = {**identity, "stable_game_id": gid_close} if gid_close else identity
            fresh_game = res_game(fresh_state, close_identity, fallback_index=None) if gid_close else res_game(fresh_state, identity, fallback_index=game_index)
            orig_paths = sorted({str(p).strip() for p in (game_snapshot.get("save_paths") or []) if str(p).strip()})
            fresh_paths = sorted({str(p).strip() for p in ((fresh_game or {}).get("save_paths") or []) if str(p).strip()})
            if settled_timed_out_early:
                reason = "Session end could not be reliably confirmed; automatic backup skipped. You can take a manual snapshot once safe."
                if want_vault:
                    vault_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "reason": reason, "captured_at": None, "from_this_launch": False}
                if want_zip:
                    zip_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "backup": None, "reason": reason, "captured_at": None, "from_this_launch": False}
            elif not game_snapshot or fresh_game is None:
                reason = "Game was removed from the library; automatic backup skipped."
                if want_vault:
                    vault_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "reason": reason, "captured_at": None, "from_this_launch": False}
                if want_zip:
                    zip_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "backup": None, "reason": reason, "captured_at": None, "from_this_launch": False}
            elif orig_paths != fresh_paths:
                reason = "Game save paths changed during the session; automatic backup skipped."
                if want_vault:
                    vault_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "reason": reason, "captured_at": None, "from_this_launch": False}
                if want_zip:
                    zip_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "backup": None, "reason": reason, "captured_at": None, "from_this_launch": False}
            else:
                run_zip = want_zip and bool(fresh_paths)
                if want_zip and not fresh_paths:
                    zip_outcome = {"status": "no_saves", "job_id": None, "snapshot_id": None, "backup": None, "reason": "No explicit save paths configured for this game.", "captured_at": None, "from_this_launch": True}
                token_id = None
                conflict = None
                if (run_zip or want_vault) and gid_close:
                    token_id, conflict = try_reserve_save_op(
                        gid_close,
                        "finalizing_backup",
                        launch_id=launch_id,
                        label="Finishing backup",
                        block_if_running=True,
                        exclude_launch_id=launch_id,
                    )
                if conflict is not None:
                    reason = "Skipped because another session or save operation is already active for this game."
                    if want_vault:
                        vault_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "reason": reason, "captured_at": None, "from_this_launch": False}
                    if run_zip:
                        zip_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "backup": None, "reason": reason, "captured_at": None, "from_this_launch": False}
                else:
                    active_workers = {"n": 0}
                    worker_lock = threading.Lock()

                    def _release_once():
                        with worker_lock:
                            active_workers["n"] -= 1
                            should_free = active_workers["n"] <= 0
                        if should_free and gid_close and token_id is not None:
                            release_save_op(gid_close, token_id)

                    jm = _ns("JOB_MANAGER", None)
                    if run_zip:
                        try:
                            zip_copy = copy.deepcopy(fresh_game)
                            backup_lim = settings.get("save_backup_limit", 10)
                            archive = bk_saves(zip_copy, data_parent / "save-backups", label="on-close")
                            enf_limit(zip_copy, data_parent / "save-backups", backup_lim)
                            bname = archive.name if archive is not None else None
                            zip_outcome = {
                                "status": "saved" if bname else "no_saves",
                                "job_id": None,
                                "snapshot_id": None,
                                "backup": bname,
                                "reason": "" if bname else "No configured save paths currently exist.",
                                "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if bname else None,
                                "from_this_launch": True,
                            }
                        except FileNotFoundError:
                            zip_outcome = {"status": "no_saves", "job_id": None, "snapshot_id": None, "backup": None, "reason": "No configured save paths currently exist.", "captured_at": None, "from_this_launch": True}
                        except PermissionError:
                            zip_outcome = {"status": "skipped", "job_id": None, "snapshot_id": None, "backup": None, "reason": "Permission denied accessing save files; automatic backup skipped.", "captured_at": None, "from_this_launch": True}
                        except (OSError, ValueError) as error:
                            zip_outcome = {"status": "failed", "job_id": None, "snapshot_id": None, "backup": None, "reason": str(error), "captured_at": None, "from_this_launch": True}

                    if want_vault:
                        try:
                            from api_errors import VaultNoSaves
                            from pkg.parity.parity_save_vault import create_snapshot as vault_create_snapshot
                            keep_vault = settings.get("save_vault_keep", 5)
                            vault_lid = launch_id if history_on else None
                            if jm is not None:
                                job_name = f"save-vault-snapshot:{gid_close or 'game'}"
                                prev_snap = jm.snapshot(job_name) if hasattr(jm, "snapshot") else {}
                                prev_active_jid = (
                                    str(prev_snap.get("job_id") or "")
                                    if isinstance(prev_snap, dict) and prev_snap.get("state") in {"queued", "running"}
                                    else ""
                                )
                                vault_worker_released = {"done": False}
                                vault_unscheduled = {"flag": False}

                                def _release_vault_worker():
                                    with worker_lock:
                                        if vault_worker_released["done"]:
                                            return
                                        vault_worker_released["done"] = True
                                    _release_once()

                                def _mark_unscheduled():
                                    vault_unscheduled["flag"] = True
                                    _release_vault_worker()

                                active_workers["n"] += 1
                                vault_game_copy = copy.deepcopy(fresh_game)

                                def _vault_worker(ctx, g=vault_game_copy, dp=data_parent, kv=keep_vault, vlid=vault_lid, lid=launch_id):
                                    try:
                                        snap = vault_create_snapshot(
                                            dp, g, trigger="session_close", include_shared=False,
                                            keep=kv, launch_id=vlid, cancel_event=ctx,
                                            progress_cb=lambda current, total: ctx.progress(
                                                current=current,
                                                total=total,
                                                message="Backing up saves to Vault",
                                            ),
                                        )
                                        patch_session_recap_field(
                                            lid,
                                            "vault",
                                            {
                                                "status": "saved",
                                                "job_id": ctx.job_id,
                                                "snapshot_id": snap.get("snapshot_id"),
                                                "reason": "",
                                                "captured_at": snap.get("created_at"),
                                                "from_this_launch": True,
                                            },
                                        )
                                        return snap
                                    except VaultNoSaves:
                                        patch_session_recap_field(
                                            lid,
                                            "vault",
                                            {
                                                "status": "no_saves",
                                                "job_id": ctx.job_id,
                                                "snapshot_id": None,
                                                "reason": "No eligible saves found.",
                                                "captured_at": None,
                                                "from_this_launch": True,
                                            },
                                        )
                                        return {"no_saves": True, "game_id": gid_close, "trigger": "session_close", "reason": "No eligible saves found."}
                                    except Exception as err:
                                        st = "cancelled" if ctx.is_cancelled() else "failed"
                                        err_msg = str(err)
                                        patch_session_recap_field(
                                            lid,
                                            "vault",
                                            {
                                                "status": st,
                                                "job_id": ctx.job_id,
                                                "snapshot_id": None,
                                                "reason": err_msg,
                                                "captured_at": None,
                                                "from_this_launch": True,
                                            },
                                        )
                                        raise
                                    finally:
                                        _release_vault_worker()

                                input_meta = {
                                    "game_id": gid_close,
                                    "trigger": "session_close",
                                }
                                if history_on and launch_id:
                                    input_meta["launch_id"] = launch_id
                                try:
                                    try:
                                        submitted = jm.submit(
                                            job_name,
                                            _vault_worker,
                                            operation_type="saves.backup",
                                            input_data=input_meta,
                                            on_unscheduled=_mark_unscheduled,
                                        )
                                    except TypeError:
                                        submitted = jm.submit(job_name, _vault_worker)
                                except Exception:
                                    _release_vault_worker()
                                    raise
                                jid_v = str((submitted or {}).get("job_id") or "")
                                if vault_unscheduled["flag"] or not jid_v or (prev_active_jid and jid_v == prev_active_jid):
                                    _release_vault_worker()
                                    vault_outcome = {
                                        "status": "skipped",
                                        "job_id": None,
                                        "snapshot_id": None,
                                        "reason": "Skipped because another Save Vault snapshot job is already running for this game.",
                                        "captured_at": None,
                                        "from_this_launch": False,
                                    }
                                else:
                                    if gid_close and token_id is not None and jid_v:
                                        attach_save_op_job(gid_close, token_id, jid_v)
                                    vault_outcome = {
                                        "status": "running",
                                        "job_id": jid_v or None,
                                        "snapshot_id": None,
                                        "reason": "Backing up saves",
                                        "captured_at": None,
                                        "from_this_launch": True,
                                    }
                            else:
                                try:
                                    snap = vault_create_snapshot(
                                        data_parent, fresh_game, trigger="session_close",
                                        include_shared=False, keep=keep_vault, launch_id=vault_lid,
                                    )
                                    vault_outcome = {
                                        "status": "saved",
                                        "job_id": None,
                                        "snapshot_id": snap.get("snapshot_id"),
                                        "reason": "",
                                        "captured_at": snap.get("created_at"),
                                        "from_this_launch": True,
                                    }
                                except VaultNoSaves:
                                    vault_outcome = {
                                        "status": "no_saves",
                                        "job_id": None,
                                        "snapshot_id": None,
                                        "reason": "No eligible saves found.",
                                        "captured_at": None,
                                        "from_this_launch": True,
                                    }
                        except Exception as error:
                            LOGGER.debug("Save Vault on-close snapshot skipped/failed", exc_info=True)
                            vault_outcome = {
                                "status": "failed",
                                "job_id": None,
                                "snapshot_id": None,
                                "reason": str(error),
                                "captured_at": None,
                                "from_this_launch": True,
                            }
                    if active_workers["n"] == 0 and gid_close and token_id is not None:
                        release_save_op(gid_close, token_id)
        if game_snapshot:
            try:
                obs_rec(game_snapshot, started, settings)
            except (OSError, ValueError, FileNotFoundError):
                pass
            try:
                cls_store(game_snapshot, settings)
            except (OSError, ValueError):
                pass
            # Quick Resume (T1): adopt the suspend state the armed adapter
            # captured at exit. Capture must never fail session bookkeeping.
            try:
                cap_resume = _ns("collect_resume_state", collect_resume_state)
                cap_resume(
                    game_snapshot, settings, profiles=state.get("profiles"),
                    data_parent=data_parent, launch_id=launch_id,
                    started_at=started,
                    # A timed-out or crashed/killed session may have produced a
                    # truncated auto-state; never promote it over a good one.
                    session_confirmed=(
                        not settled_timed_out_early
                        and _history_exit_code(exit_code) == 0
                    ),
                )
            except Exception:
                LOGGER.exception("Resume-state capture failed for session %s", launch_id)

        session_result = {"game_name": original_game_name, "session": {}}
        playtime_before = {"total": 0}

        def mutate(state):
            settings = state.get("settings", {})
            game = res_game(state, identity, fallback_index=game_index)
            if game is not None:
                playtime_before["total"] = int(game.get("playtime_seconds", 0) or 0)
                game["playtime_seconds"] = playtime_before["total"] + seconds
                apply_progress_automation(game, settings)
                for key in ("video_recording", "recording", "last_recording"):
                    if key in game_snapshot:
                        game[key] = game_snapshot[key]
                game_name_local = game.get("name", "Untitled")
            else:
                game_name_local = original_game_name
            code_val = _history_exit_code(exit_code)
            if settled_timed_out_early:
                outcome_kind = "timed_out"
            elif code_val == 0:
                outcome_kind = "clean"
            elif code_val < 0:
                outcome_kind = "signaled"
            else:
                outcome_kind = "failed"
            session_local = {
                "launch_id": launch_id,
                "game": game_name_local,
                "platform": str((game or {}).get("platform") or game_snapshot.get("platform") or running_snapshot.get("platform") or ""),
                "started": started.isoformat(timespec="seconds"),
                "stopped": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "seconds": seconds,
                "exit_code": code_val,
                "timed_out": bool(settled_timed_out_early),
                "outcome": outcome_kind,
                "game_id": str((game or {}).get("game_id") or identity.get("stable_game_id") or ""),
                # A session that ended while recaps were off must stay
                # un-recap-able after a restart, when the in-memory suppression set
                # is gone and the recap route falls back to this row (RH-124).
                "recap_suppressed": not settings.get("session_recap_enabled", True),
            }
            if settings.get("track_session_history", True):
                history = state.setdefault("history", [])
                _normalize_history_entries(history, state.get("games", []))
                history.append(session_local)
                history[:] = history[-500:]

            # Remove from active_sessions
            state["active_sessions"] = [s for s in state.get("active_sessions", []) if s.get("launch_id") != launch_id]

            session_result.update({"game_name": game_name_local, "session": session_local})
        upd_st(mutate)
        session_committed = True
        try:
            from pkg.parity.parity_tray_recent import write_recent_games

            write_recent_games(data_parent, load_fn())
        except (OSError, ValueError, TypeError, AttributeError):
            LOGGER.exception("Could not publish recent games for the tray")
        game_name = session_result["game_name"]
        session = session_result["session"]
        # Lifecycle event (F1e): playtime milestone when a session crosses an
        # hour boundary. Small payload: ids + the new hour count only.
        hours_before = playtime_before["total"] // 3600
        hours_after = (playtime_before["total"] + seconds) // 3600
        if hours_after > hours_before:
            emit_plugin_event(data_parent / "plugins", "playtime_milestone", {
                "game_id": session.get("game_id", ""),
                "name": game_name,
                "hours": hours_after,
                "playtime_seconds": playtime_before["total"] + seconds,
            })
    except BaseException as error:  # noqa: BLE001 - publish the stop, then re-raise
        # The terminal events below must still go out when the watcher fails
        # early: clients otherwise show a session that never ends. Remember the
        # error and re-raise it after they are published.
        failure = error
    finally:
        if not session_committed:
            try:
                def remove_failed_session(state):
                    state["active_sessions"] = [
                        item for item in state.get("active_sessions", [])
                        if not isinstance(item, dict) or item.get("launch_id") != launch_id
                    ]
                upd_st(remove_failed_session)
            except Exception:
                LOGGER.exception("Failed to clean up session %s after watcher failure", launch_id)
        with PROCESS_LOCK:
            running = RUNNING.pop(launch_id, {})
            PROCESSES.pop(launch_id, None)
        # Safety net for a failure before the normal release: the replay
        # refcount is process-wide, so leaking it stops OBS from ever stopping
        # the buffer for the rest of the run.
        _release_replay(running)
        try:
            lease.restore()
        except Exception:  # never let performance tuning break session bookkeeping
            LOGGER.exception("restore_perf failed")
    # S26: `exit_code` is a `WaitResult` namedtuple at this point, and json.dumps
    # serializes a tuple as an *array* -- so the client received
    # `"exit_code":[1,false]`, `Number([1,false])` was NaN, and the "Session
    # failed" branch was dead code. Every failed launch was reported to the user
    # as a success. History already had `_history_exit_code` for exactly this
    # shape (1.10.0 persisted the same array); these two events just never went
    # through it. Normalize once, here, and publish the int plus the timeout flag
    # separately so nothing downstream has to know a namedtuple existed.
    settled_exit_code = _history_exit_code(exit_code)
    settled_timed_out = bool(exit_code[1]) if isinstance(exit_code, (list, tuple)) and len(exit_code) > 1 else False
    sess_ev("stopped", launch_id, game_name, exit_code=settled_exit_code, timed_out=settled_timed_out, seconds=seconds)
    pub_sess_ev(build_event("session.stopped", {
        "launch_id": launch_id,
        "game_id": running_snapshot.get("stable_game_id", ""),
        "name": game_name,
        "seconds": seconds,
        "exit_code": settled_exit_code,
        "timed_out": settled_timed_out,
        "started_at": session.get("started", ""),
        "stopped_at": datetime.now().isoformat(timespec="seconds"),
    }))
    # S2 session recap: publish once the session row is committed, only when
    # history tracking and the recap card are both enabled.
    if session_committed and settings.get("track_session_history", True) and settings.get("session_recap_enabled", True):
        try:
            from pkg.state.sse import publish_session_recap
            pub_recap = _ns("publish_session_recap", publish_session_recap)
            pub_recap(
                launch_id=launch_id,
                session=session,
                game_name=game_name,
                exit_code=_history_exit_code(exit_code),
                seconds=seconds,
                state=load_fn(),
                game_before=game_snapshot,
                identity=identity,
                data_parent=data_parent,
                fallback_index=game_index,
                vault_outcome=vault_outcome,
                zip_outcome=zip_outcome,
            )
        except Exception:
            LOGGER.exception("Failed to publish session recap")
    if not os.environ.get("OPENBOX_SAFE_MODE"):
        run_pl(data_parent / "plugins", "after_session", session)
    try:
        sync_fn = _ns("sync_cloud", None)
        if sync_fn:
            sync_fn()
    except (OSError, ValueError):
        pass
    if running.get("restart"):
        state = load_fn()
        target = res_game(state, identity, fallback_index=game_index)
        if target is not None:
            index = state["games"].index(target)
            stable_id = str(target.get("game_id") or "")
            # A backup-on-close job may still hold this game's save reservation, and
            # start_game refuses while one runs (SAVE_OPERATION_IN_PROGRESS). Waiting
            # keeps a restart working; the old silent except turned the conflict into
            # a no-op (RH-135).
            try:
                from pkg.state.registry import active_save_op

                deadline = time.monotonic() + RESTART_SAVE_OP_GRACE_SECONDS
                while active_save_op(stable_id) and time.monotonic() < deadline:
                    time.sleep(0.05)
            except (ImportError, OSError, ValueError):
                pass
            try:
                start_fn(index, stable_game_id=stable_id)
            except (OSError, ValueError, IndexError) as error:
                LOGGER.warning(
                    "Session restart for %s after %s did not start: %s",
                    stable_id,
                    launch_id,
                    error,
                )
    if failure is not None:
        # The watcher failed; the stopped events and cleanup above already ran.
        raise failure
