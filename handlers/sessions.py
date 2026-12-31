"""SessionHandlers capability handlers. Launch, session lifecycle, running/history, shutdown, recovery, and Big Box."""

from pkg.state.cache import bump_plugin_epoch
import subprocess
from pathlib import Path
from urllib.parse import parse_qs

from openbox import STATE_STORE, load_state, recover_state as recover_library_state
from pkg.parity.launch_tokens import build_launch_args
from pkg.parity.parity_insights import timeline_groups
from pkg.platform_compat import IS_WINDOWS, launch_kwargs, open_path, split_command, user_symlink_component
from routes.registry import route
from pkg.state import registry as _state_registry
from webapp_state import PROCESS_LOCK, RUNNING, SESSION_EVENTS, STATE_LOCK, bump_media_epoch, clear_file_probe_cache, control_game_session, game_from_payload, load_state_view, start_game

_BIGBOX_ENTERED = False


def _invalidate_after_out_of_band_restore():
    """Refresh every cache after recovery rewrote library.json behind them.

    A snapshot restore or a backup recovery replaces the state file out of
    band, so the public-state projection, the file-probe cache, the plugin
    library cache, and the SQLite read model all still describe the old file.
    """
    from pkg.state.cache import SQLITE_READ_MODEL, invalidate_state_cache

    invalidate_state_cache()
    clear_file_probe_cache()
    bump_plugin_epoch()
    SQLITE_READ_MODEL.invalidate()
    SQLITE_READ_MODEL.schedule_rebuild()
    bump_media_epoch()


class SessionHandlers:
    @route("GET", "/api/running")
    def _api_get_api_running(self, parsed):
        try:
            after = int(parse_qs(parsed.query).get("after", ["0"])[0])
        except ValueError:
            after = 0
        state = load_state_view()
        abandoned = [s for s in state.get('active_sessions', []) if s.get('status') == 'abandoned']
        with PROCESS_LOCK:
            payload = {
                "running": list(RUNNING.values()),
                "abandoned": abandoned,
                "events": [event for event in SESSION_EVENTS if event["id"] > after],
                "last_event": _state_registry.EVENT_SEQUENCE,
            }
        self.send_json(200, payload)
        return

    @route("GET", "/api/history")
    def _api_get_api_history(self, parsed):
        try:
            limit = min(500, max(1, int(parse_qs(parsed.query).get("limit", ["100"])[0])))
        except ValueError:
            limit = 100
        state_view = load_state_view()
        history = list(reversed(state_view.get("history", [])[-limit:]))
        self.send_json(200, {"history": history, "enabled": state_view.get("settings", {}).get("track_session_history", True)})
        return

    @route("POST", "/api/launch")
    def _api_post_api_launch(self, payload):
        self.launch(payload)

    @route("POST", "/api/session/control")
    def _api_post_api_session_control(self, payload):
        self.control_session(payload)

    @route("POST", "/api/session/cleanup")
    def _api_post_api_session_cleanup(self, payload):
        launch_id = payload.get("launch_id")
        def mutate(state):
            state["active_sessions"] = [s for s in state.get("active_sessions", []) if s.get("launch_id") != launch_id]
        from openbox import update_state
        update_state(mutate)
        self.send_json(200, {"ok": True})

    @route("POST", "/api/bigbox/mode")
    def _api_post_api_bigbox_mode(self, payload):
        self.bigbox_mode_switch(payload)

    @route("POST", "/api/state/recover")
    def _api_post_api_state_recover(self, payload):
        self.recover_state(payload)

    @route("POST", "/api/shutdown")
    def _api_post_api_shutdown(self, payload):
        self.shutdown(payload)

    @route("POST", "/api/extra/launch")
    def _api_post_api_extra_launch(self, payload):
        self.launch_extra(payload)

    def launch(self, payload):
        from api_errors import BadRequest

        # Trim first: `{"game_id": "   "}` used to pass the "is an id present"
        # guard, strip to "", and launch games[0] instead of failing. A stable id
        # also wins over a missing/`null` legacy id instead of being rejected.
        stable_game_id = str(payload.get("game_id") or "").strip()
        raw_id = payload.get("id")
        raw_legacy = payload.get("legacy_id")
        if not stable_game_id and raw_id is None and raw_legacy is None:
            raise ValueError("Game id is required.")
        if stable_game_id:
            state = load_state()
            game = game_from_payload(state, payload)
            legacy_id = state["games"].index(game)
        else:
            try:
                legacy_id = int(raw_id if raw_id is not None else raw_legacy)
            except (KeyError, TypeError, ValueError):
                raise BadRequest("missing or invalid game id") from None
        self.send_json(200, {"ok": True, **start_game(legacy_id, stable_game_id=stable_game_id)})

    def control_session(self, payload):
        launch_id = str(payload.get("launch_id", ""))
        action = str(payload.get("action", ""))
        self.send_json(200, control_game_session(launch_id, action))

    def recover_state(self, payload=None):
        payload = payload or {}
        if payload.get("dry_run"):
            with STATE_LOCK:
                games_list = load_state().get("games", [])
                return self.send_json(200, {
                    "dry_run": True,
                    "backup_available": STATE_STORE.backup_path.is_file(),
                    "snapshots": STATE_STORE.snapshots(),
                    "games": len(games_list) if isinstance(games_list, list) else 0,
                })
        if payload.get("snapshot"):
            # The restore rewrites library.json out of band, so it owns the
            # state lock for its whole duration: a concurrent writer that read
            # the pre-restore state would otherwise save it back over the
            # restore, and every cache would keep answering from the old file.
            with STATE_LOCK:
                state = STATE_STORE.restore_snapshot(str(payload["snapshot"]))
            _invalidate_after_out_of_band_restore()
            return self.send_json(200, {"ok": True, "games": len(state.get("games", [])), "snapshot": str(payload["snapshot"])})
        with STATE_LOCK:
            state = recover_library_state()
        _invalidate_after_out_of_band_restore()
        self.send_json(200, {"ok": True, "games": len(state.get("games", []))})

    def shutdown(self, payload):
        force = bool(payload.get("force"))
        stopped = []
        with PROCESS_LOCK:
            launch_ids = list(RUNNING.keys())
        for launch_id in launch_ids:
            try:
                control_game_session(launch_id, "kill" if force else "stop")
                stopped.append(launch_id)
            except ValueError:
                pass
        return self.send_json(200, {"stopped": len(stopped), "forced": force})

    def bigbox_mode_switch(self, payload):
        global _BIGBOX_ENTERED
        key = "bigbox_shutdown_commands"
        if payload.get("entering"):
            _BIGBOX_ENTERED = True
            return self.send_json(200, {"ok": True, "entering": True})
        commands = 0
        if _BIGBOX_ENTERED:
            _BIGBOX_ENTERED = False
            for command in load_state().get("settings", {}).get(key, []):
                try:
                    args = split_command(str(command))
                    args[0] = str(Path(args[0]).expanduser())
                    subprocess.Popen(args, **launch_kwargs())
                    commands += 1
                except (OSError, ValueError, IndexError):
                    import logging
                    logging.getLogger(__name__).debug('bigbox_mode_switch command failed', exc_info=True)
        self.send_json(200, {"ok": True, "entering": False, "commands": commands})

    @route("GET", "/api/v2/history/timeline")
    def _api_get_api_v2_history_timeline(self, parsed):
        from api_errors import BadRequest

        qs = parse_qs(parsed.query or "")
        days_raw = qs.get("days", [""])[0].strip() if qs.get("days") else ""
        days = 90
        if days_raw:
            try:
                days = int(days_raw)
            except (TypeError, ValueError) as error:
                raise BadRequest("days must be an integer") from error
            if not 1 <= days <= 366:
                raise BadRequest("days must be between 1 and 366")
        state = load_state()
        self.send_json(200, timeline_groups(state, days=days))
        return

    @route("GET", "/api/v2/sessions/recap")
    def _api_get_api_v2_sessions_recap(self, parsed):
        from api_errors import NotFound
        from pkg.state.sse import last_session_recap, session_recap_from_history

        state = load_state()
        settings = state.get("settings", {}) if isinstance(state, dict) else {}
        if not settings.get("track_session_history", True) or not settings.get("session_recap_enabled", True):
            raise NotFound("Session recap is not available.")
        qs = parse_qs(parsed.query or "")
        wanted_launch = str((qs.get("launch_id") or [""])[0]).strip()
        recap = last_session_recap() or session_recap_from_history(state)
        if recap is None:
            raise NotFound("No session recap is available.")
        if wanted_launch and str(recap.get("launch_id") or "") != wanted_launch:
            raise NotFound("Session recap for that launch is not available.")
        self.send_json(200, recap)
        return

    def launch_extra(self, payload):
        from api_errors import BadRequest

        state = load_state()
        game = game_from_payload(state, payload)
        kind = payload.get("kind")
        if kind not in {"applications", "versions", "documents"}:
            raise ValueError("Unknown extra type.")
        # A negative index used to index from the end of the list, so
        # `{"index": -1}` launched the *last* extra instead of failing (RH-25).
        try:
            index = int(payload.get("index"))
        except (TypeError, ValueError):
            raise BadRequest("index must be a non-negative integer.") from None
        if index < 0:
            raise BadRequest("index must be a non-negative integer.")
        entries = game.get(kind) or []
        if not isinstance(entries, list) or index >= len(entries):
            raise BadRequest("Extra entry not found.")
        extra = entries[index]
        if not isinstance(extra, dict):
            raise BadRequest("Extra entry not found.")
        raw_path = str(extra.get("path") or "").strip()
        path = Path(raw_path).expanduser()
        # The entry is launched (and its directory becomes the child's cwd), so it
        # must be a real absolute path: a symlinked or relative target let a
        # hand-edited library point the launcher at anything (RH-25).
        if not raw_path or not path.is_absolute():
            raise BadRequest("Extra path must be absolute.")
        if user_symlink_component(path) is not None:
            raise BadRequest("Extra path may not contain symlinks.")
        if kind == "documents":
            # Documents are stored as approved media paths; re-approve on launch
            # so a hand-edited library cannot make the server open an arbitrary
            # file. `must_exist=True` also rejects directories.
            from webapp_state import approved_media_path

            try:
                path = approved_media_path(path, must_exist=True)
            except (OSError, ValueError) as error:
                raise BadRequest(f"Document path is not an approved media file: {error}") from None
            try:
                open_path(path)
            except OSError as error:
                if IS_WINDOWS:
                    raise FileNotFoundError("No application is available to open documents.") from error
                raise FileNotFoundError("xdg-open is required to open documents.") from error
            self.send_json(200, {"ok": True})
            return
        # Applications and versions are launched, and their parent becomes the
        # child's cwd, so a directory is not a launchable target.
        if not path.is_file():
            raise FileNotFoundError(f"File does not exist: {path}")
        if extra.get("command"):
            args = build_launch_args(extra["command"], {}, path=str(path))
        else:
            args = [str(path)]
        subprocess.Popen(args, cwd=str(path.parent), **launch_kwargs())
        self.send_json(200, {"ok": True})


