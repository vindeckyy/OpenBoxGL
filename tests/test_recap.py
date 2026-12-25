"""Tests for the S2 session recap card.

Covers the finish_session recap publish block, the SSE recap store in
pkg/state/sse.py, and the ``GET /api/v2/sessions/recap`` route. Each test
file runs in its own process via run_all_tests.sh, so a module-level
OPENBOX_DATA_DIR tempdir is safe and keeps every DATA binding consistent.
"""

import json
import os
import queue
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["OPENBOX_DATA_DIR"] = _TMP.name
os.environ["OPENBOX_SAFE_MODE"] = "1"


class FinishedProcess:
    """Minimal process double: already exited with a fixed code."""

    pid = 0

    def __init__(self, code=0):
        self._code = code

    def wait(self):
        return self._code

    def poll(self):
        return self._code


def _fresh_state(**overrides):
    state = {"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []}
    state.update(overrides)
    return state


class RecapBase(unittest.TestCase):
    def setUp(self):
        import web_app
        from openbox import STATE_STORE, load_state
        from webapp_state import PROCESSES, PROCESS_LOCK, RUNNING, SESSION_EVENTS
        from pkg.state import sse

        self.web_app = web_app
        self.sse = sse
        self.STATE_STORE = STATE_STORE
        self.load_state = load_state
        self.RUNNING = RUNNING
        self.PROCESS_LOCK = PROCESS_LOCK
        STATE_STORE.save(_fresh_state())
        with PROCESS_LOCK:
            RUNNING.clear()
            PROCESSES.clear()
        SESSION_EVENTS.clear()
        sse.LAST_SESSION_RECAP.clear()
        sse.SESSION_RA_BASELINES.clear()
        self.subscriber = queue.Queue()
        sse.register_event_subscriber(self.subscriber)
        self.addCleanup(sse.unregister_event_subscriber, self.subscriber)

    def tearDown(self):
        # Drain any leftovers so a failure cannot leak events between tests.
        while not self.subscriber.empty():
            self.subscriber.get_nowait()

    def _events(self):
        events = []
        while True:
            try:
                events.append(self.subscriber.get_nowait())
            except queue.Empty:
                return events

    def _recap_events(self):
        return [
            json.loads(data)
            for kind, data in self._events()
            if kind == "session.recap"
        ]

    def _game_id(self, index=0):
        return self.load_state()["games"][index]["game_id"]

    def _seed_running(self, launch_id="lid-1", game_name="Chrono Trigger", index=0):
        gid = self._game_id(index)
        with self.PROCESS_LOCK:
            self.RUNNING[launch_id] = {"stable_game_id": gid, "game": game_name}
        return gid

    def _finish(self, launch_id="lid-1", index=0, code=0, wait_side_effect=None):
        from webapp_state import finish_session

        if wait_side_effect is None:
            finish_session(launch_id, index, datetime.now(), FinishedProcess(code), mock.Mock())
            return
        real_wait = self._real_wait_for_exit()

        def wait_then(process, game, settings):
            wait_side_effect()
            return real_wait(process, game, settings)

        with mock.patch("webapp_state.wait_for_exit", side_effect=wait_then):
            finish_session(launch_id, index, datetime.now(), FinishedProcess(code), mock.Mock())

    @staticmethod
    def _real_wait_for_exit():
        from pkg.parity.parity_tracking import wait_for_exit
        return wait_for_exit

    def handler(self):
        h = self.web_app.Handler.__new__(self.web_app.Handler)
        h.responses = []
        h.send_json = lambda status, payload: h.responses.append((status, payload))
        return h

    def _ra_cache_dir(self):
        from openbox import DATA
        return Path(DATA).parent / "cache" / "retroachievements"

    def _write_ra_cache(self, game_id, **fields):
        cache_dir = self._ra_cache_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {"game_id": game_id}
        payload.update(fields)
        (cache_dir / f"{game_id}.json").write_text(json.dumps(payload), encoding="utf-8")
        self.addCleanup(lambda: (cache_dir / f"{game_id}.json").unlink(missing_ok=True))


class RecapPublishTest(RecapBase):
    def test_recap_event_and_store_on_session_end(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true", "screenshots": ["a.png"]}],
            settings={"track_session_history": True},
        ))
        gid = self._seed_running()
        self._finish()
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        payload = recaps[0]
        self.assertEqual(payload["launch_id"], "lid-1")
        self.assertEqual(payload["game_id"], gid)
        self.assertEqual(payload["name"], "Chrono Trigger")
        self.assertGreaterEqual(payload["seconds"], 1)
        self.assertEqual(payload["exit_code"], 0)
        self.assertFalse(payload["partial"])
        self.assertFalse(payload["game_missing"])
        self.assertEqual(payload["screenshots_taken"], 0)
        self.assertIn("started_at", payload)
        self.assertIn("stopped_at", payload)
        self.assertIn("ra", payload)
        self.assertIn("resume_state_available", payload)
        self.assertIn("capture", payload)
        self.assertEqual(self.sse.last_session_recap(), payload)

    def test_recap_fields_for_killed_session(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Crasher", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running(game_name="Crasher")
        self._finish(code=3)
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        payload = recaps[0]
        self.assertEqual(payload["exit_code"], 3)
        self.assertTrue(payload["partial"])
        self.assertEqual(payload["name"], "Crasher")

    def test_no_recap_when_history_tracking_off(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": False},
        ))
        self._seed_running()
        with mock.patch(
            "pkg.parity.parity_resume.resume_status",
            return_value={"enabled": True, "capable": True, "available": True, "stale": False},
        ):
            self._finish()
        self.assertEqual(self._recap_events(), [])
        self.assertIsNone(self.sse.last_session_recap())

    def test_no_recap_when_recap_toggle_off(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True, "session_recap_enabled": False},
        ))
        self._seed_running()
        self._finish()
        self.assertEqual(self._recap_events(), [])
        self.assertIsNone(self.sse.last_session_recap())

    def test_recap_missing_game_is_name_only(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Deleted Mid Session", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running(game_name="Deleted Mid Session")

        def drop_game():
            state = self.load_state()
            state["games"] = []
            self.STATE_STORE.save(state)

        self._finish(wait_side_effect=drop_game)
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        payload = recaps[0]
        self.assertTrue(payload["game_missing"])
        self.assertEqual(payload["name"], "Deleted Mid Session")
        self.assertTrue(payload["partial"])

    def test_recap_counts_screenshots_taken_during_session(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true", "screenshots": ["old.png"]}],
            settings={"track_session_history": True},
        ))
        self._seed_running()

        def add_screenshot():
            state = self.load_state()
            state["games"][0].setdefault("screenshots", []).append("new.png")
            self.STATE_STORE.save(state)

        self._finish(wait_side_effect=add_screenshot)
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        self.assertEqual(recaps[0]["screenshots_taken"], 1)

    def test_recap_ra_delta_from_cache(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true", "ra_game_id": "1234"}],
            settings={"track_session_history": True},
        ))
        gid = self._seed_running()
        self._write_ra_cache(gid, earned=5, earned_hardcore=2, total=50, progress_pct=10.0)
        # Session start captures the RA baseline through session_event.
        self.sse.session_event("started", "lid-1", "Chrono Trigger")

        def bump_ra_cache():
            self._write_ra_cache(gid, earned=8, earned_hardcore=4, total=50, progress_pct=16.0)

        self._finish(wait_side_effect=bump_ra_cache)
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        ra = recaps[0]["ra"]
        self.assertTrue(ra["tracked"])
        self.assertTrue(ra["available"])
        self.assertEqual(ra["earned"], 8)
        self.assertEqual(ra["earned_hardcore"], 4)
        self.assertEqual(ra["total"], 50)
        self.assertEqual(ra["earned_delta"], 3)
        self.assertEqual(ra["earned_hardcore_delta"], 2)
        self.assertTrue(ra["baseline"])

    def test_recap_ra_untracked_game(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "No RA", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running(game_name="No RA")
        self._finish()
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        ra = recaps[0]["ra"]
        self.assertFalse(ra["tracked"])
        self.assertFalse(ra["available"])
        self.assertEqual(ra["earned_delta"], 0)

    def test_recap_detects_resume_state(self):
        from openbox import DATA
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        gid = self._seed_running()
        states_dir = Path(DATA).parent / "resume_states" / f"{gid}-slot0"
        states_dir.mkdir(parents=True, exist_ok=True)
        (states_dir / "meta.json").write_text(json.dumps({"game_id": gid}), encoding="utf-8")
        self.addCleanup(lambda: __import__("shutil").rmtree(Path(DATA).parent / "resume_states", ignore_errors=True))
        with mock.patch(
            "pkg.parity.parity_resume.resume_status",
            return_value={"enabled": True, "capable": True, "available": True, "stale": False},
        ):
            self._finish()
        recaps = self._recap_events()
        self.assertEqual(len(recaps), 1)
        self.assertTrue(recaps[0]["resume_state_available"])

    def test_recap_reports_progress_for_quick_actions(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true", "progress": "Playing"}],
            settings={"track_session_history": True},
        ))
        self._seed_running()
        self._finish()
        recaps = self._recap_events()
        self.assertEqual(recaps[0]["progress"], "Playing")


class RecapRouteTest(RecapBase):
    def _call(self, path="/api/v2/sessions/recap"):
        from urllib.parse import urlparse
        h = self.handler()
        h._api_get_api_v2_sessions_recap(urlparse(path))
        return h

    def test_route_returns_last_session_recap(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running()
        self._finish()
        self._events()  # drain SSE queue; route must serve the stored recap
        h = self._call()
        self.assertEqual(h.responses[0][0], 200)
        payload = h.responses[0][1]
        self.assertEqual(payload["launch_id"], "lid-1")
        self.assertEqual(payload["name"], "Chrono Trigger")
        self.assertIn("ra", payload)

    def test_route_404_when_no_session(self):
        self.STATE_STORE.save(_fresh_state(settings={"track_session_history": True}))
        from api_errors import NotFound
        with self.assertRaises(NotFound):
            self._call()

    def test_route_404_when_history_tracking_off(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": False},
            history=[{"game": "Old", "started": "2026-01-01T00:00:00", "seconds": 5, "exit_code": 0, "game_id": "g1"}],
        ))
        from api_errors import NotFound
        with self.assertRaises(NotFound):
            self._call()

    def test_route_404_when_recap_toggle_off(self):
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True, "session_recap_enabled": False},
            history=[{"game": "Old", "started": "2026-01-01T00:00:00", "seconds": 5, "exit_code": 0, "game_id": "g1"}],
        ))
        from api_errors import NotFound
        with self.assertRaises(NotFound):
            self._call()

    def test_route_falls_back_to_latest_history_entry(self):
        """SSE drop / restart: derive a partial recap from the newest history row."""
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        gid = self._game_id()
        state = self.load_state()
        state["history"] = [{
            "game": "Chrono Trigger",
            "started": "2026-09-01T20:00:00",
            "seconds": 900,
            "exit_code": 0,
            "game_id": gid,
        }]
        self.STATE_STORE.save(state)
        h = self._call()
        self.assertEqual(h.responses[0][0], 200)
        payload = h.responses[0][1]
        self.assertEqual(payload["game_id"], gid)
        self.assertEqual(payload["name"], "Chrono Trigger")
        self.assertEqual(payload["seconds"], 900)
        self.assertTrue(payload["partial"])
        self.assertFalse(payload["game_missing"])

    def test_route_history_fallback_missing_game(self):
        self.STATE_STORE.save(_fresh_state(settings={"track_session_history": True}))
        state = self.load_state()
        state["history"] = [{
            "game": "Deleted Game",
            "started": "2026-09-01T20:00:00",
            "seconds": 60,
            "exit_code": 0,
            "game_id": "gone-1",
        }]
        self.STATE_STORE.save(state)
        h = self._call()
        self.assertEqual(h.responses[0][0], 200)
        payload = h.responses[0][1]
        self.assertTrue(payload["game_missing"])
        self.assertEqual(payload["name"], "Deleted Game")

    def test_route_is_registered_and_authenticated(self):
        from routes import GET_TABLE, PUBLIC_GET_PATHS
        from routes.registry import _REGISTRY

        self.assertIn("/api/v2/sessions/recap", GET_TABLE)
        self.assertNotIn("/api/v2/sessions/recap", PUBLIC_GET_PATHS)
        self.assertEqual(
            GET_TABLE["/api/v2/sessions/recap"],
            "_api_get_api_v2_sessions_recap",
        )
        self.assertIn(("GET", "/api/v2/sessions/recap"), _REGISTRY)

    def test_route_requires_auth_in_dispatch(self):
        from urllib.parse import urlparse
        from routes import dispatch_get

        h = self.handler()
        h.authorized = lambda: False
        h.handle_unauthorized = lambda: h.responses.append((401, {"error": "unauthorized"}))
        dispatch_get(h, urlparse("/api/v2/sessions/recap"))
        self.assertEqual(h.responses, [(401, {"error": "unauthorized"})])

    def test_static_recap_js_is_registered_public_asset(self):
        """The card module ships as a public static asset like its siblings."""
        from routes import GET_TABLE, PUBLIC_GET_PATHS
        from routes.registry import _REGISTRY

        self.assertEqual(GET_TABLE["/static/recap.js"], "_api_get_static")
        self.assertIn("/static/recap.js", PUBLIC_GET_PATHS)
        entry = _REGISTRY.get(("GET", "/static/recap.js"))
        self.assertIsNotNone(entry)
        self.assertEqual(entry.spec, "_api_get_static")
        self.assertTrue(entry.public)


class RecapSettingsTest(RecapBase):
    def test_settings_key_registered_and_cleaned(self):
        from handlers.settings import clean_settings
        from settings_schema import KNOWN_SETTINGS

        self.assertIn("session_recap_enabled", KNOWN_SETTINGS)
        cleaned = clean_settings({"session_recap_enabled": False})
        self.assertIs(cleaned["session_recap_enabled"], False)
        cleaned_default = clean_settings({})
        self.assertIs(cleaned_default["session_recap_enabled"], True)

    def test_public_settings_exposes_key(self):
        from pkg.state.cache import _public_settings_uncached

        public = _public_settings_uncached({"settings": {"session_recap_enabled": False}, "games": []})
        self.assertIs(public["session_recap_enabled"], False)
        public_default = _public_settings_uncached({"settings": {}, "games": []})
        self.assertIs(public_default["session_recap_enabled"], True)


class RecapInternalsTest(RecapBase):
    """Branch coverage for the recap helpers' defensive paths."""

    def test_ra_cache_snapshot_rejects_empty_game_id(self):
        self.assertEqual(self.sse.ra_cache_snapshot(Path("/tmp"), ""), {})

    def test_capture_baseline_ignores_empty_launch_id(self):
        self.sse.capture_session_ra_baseline("", "g1")
        self.assertNotIn("", self.sse.SESSION_RA_BASELINES)

    def test_baseline_store_is_bounded(self):
        for i in range(self.sse.SESSION_RA_BASELINE_LIMIT + 3):
            self.sse.capture_session_ra_baseline(f"l{i}", "g")
        self.assertLessEqual(
            len(self.sse.SESSION_RA_BASELINES), self.sse.SESSION_RA_BASELINE_LIMIT
        )

    def test_ra_int_coerces_bad_values(self):
        self.assertEqual(self.sse._ra_int({"earned": object()}, "earned"), 0)

    def test_ra_block_tolerates_bad_progress_pct(self):
        block = self.sse._ra_block({"ra_game_id": "1"}, {}, {"progress_pct": "junk"})
        self.assertEqual(block["progress_pct"], 0.0)
        self.assertTrue(block["available"])

    def test_resume_state_rejects_empty_game_id(self):
        self.assertFalse(self.sse._resume_state_available(Path("/tmp"), ""))

    def test_resume_state_uses_validated_status(self):
        from openbox import DATA
        game = {"game_id": "g-77", "path": "/tmp/game.rom"}
        with mock.patch(
            "pkg.parity.parity_resume.resume_status",
            return_value={"enabled": True, "capable": True, "available": True, "stale": False},
        ):
            self.assertTrue(self.sse._resume_state_available(Path(DATA).parent, "g-77", game=game))
        with mock.patch(
            "pkg.parity.parity_resume.resume_status",
            return_value={"enabled": True, "capable": True, "available": False, "stale": False},
        ):
            self.assertFalse(self.sse._resume_state_available(Path(DATA).parent, "g-77", game=game))

    def test_capture_flags_survive_static_dir_failure(self):
        with mock.patch.object(Path, "is_file", side_effect=OSError):
            self.assertEqual(self.sse._capture_flags(), {"moment": False, "clip": False})

    def test_store_recap_ignores_non_dict(self):
        self.sse.store_session_recap("not-a-payload")
        self.assertIsNone(self.sse.last_session_recap())

    def test_publish_session_recap_swallows_internal_errors(self):
        """publish_session_recap's own except guards every step it wraps."""
        with mock.patch(
            "pkg.state.sse.build_session_recap", side_effect=RuntimeError("boom")
        ):
            self.sse.publish_session_recap(
                launch_id="x", session={}, game_name="g", exit_code=0,
                seconds=1, state={}, game_before=None, identity={},
                data_parent=Path("/tmp"),
            )
        self.assertIsNone(self.sse.last_session_recap())

    def test_publish_failure_never_breaks_finish_session(self):
        """A recap-publish crash is logged, never raised (launch.py publish block)."""
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running()
        with mock.patch(
            "pkg.state.sse.publish_session_recap", side_effect=RuntimeError("boom")
        ):
            self._finish()
        self.assertEqual(self._recap_events(), [])
        state = self.load_state()
        self.assertEqual(len(state["history"]), 1)


class RecapStoreTest(RecapBase):
    def test_last_session_recap_returns_none_initially(self):
        self.assertIsNone(self.sse.last_session_recap())

    def test_store_session_recap_roundtrip(self):
        self.sse.store_session_recap({"launch_id": "x", "name": "Game"})
        self.assertEqual(self.sse.last_session_recap(), {"launch_id": "x", "name": "Game"})

    def test_recap_event_survives_sse_drop(self):
        """No subscriber at publish time still leaves the recap retrievable."""
        self.sse.unregister_event_subscriber(self.subscriber)
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Chrono Trigger", "path": "/bin/true"}],
            settings={"track_session_history": True},
        ))
        self._seed_running()
        self._finish()
        recap = self.sse.last_session_recap()
        self.assertIsNotNone(recap)
        self.assertEqual(recap["launch_id"], "lid-1")

    def test_recap_structured_save_outcomes_toggles_history_privacy_and_launch_id_filter(self):
        from api_errors import NotFound
        from openbox import DATA
        from pkg.parity import parity_save_vault as sv
        from urllib.parse import urlparse

        save_dir = Path(DATA).parent / "pc_saves_recap"
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "slot1.sav").write_bytes(b"PC-SAVE-1")
        self.addCleanup(lambda: __import__("shutil").rmtree(save_dir, ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(Path(DATA).parent / "save-vault", ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(Path(DATA).parent / "save-backups", ignore_errors=True))

        # 1. Both on-close switches enabled -> both Vault and ZIP run independently & report outcomes
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "PC Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={
                "track_session_history": True,
                "save_management_enabled": True,
                "backup_on_close": True,
                "save_vault_enabled": True,
                "save_vault_on_close": True,
                "save_vault_keep": 5,
            },
        ))
        gid = self._seed_running(launch_id="lid-both", game_name="PC Game")
        with mock.patch("webapp_state.JOB_MANAGER", None):
            self._finish(launch_id="lid-both")
        recap = self.sse.last_session_recap()
        self.assertIsNotNone(recap)
        self.assertIn("checkpoint", recap)
        self.assertEqual(recap["vault"]["status"], "saved")
        self.assertTrue(recap["vault"]["from_this_launch"])
        self.assertIsNotNone(recap["vault"]["snapshot_id"])
        self.assertEqual(recap["zip_backup"]["status"], "saved")
        self.assertTrue(recap["zip_backup"]["from_this_launch"])
        self.assertTrue(str(recap["zip_backup"]["backup"]).endswith("-on-close.zip"))

        # Strict Moment/launch join finds this exact snapshot
        matched = sv.find_snapshot_for_launch(Path(DATA).parent, gid, "lid-both")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], recap["vault"]["snapshot_id"])

        # GET /api/v2/sessions/recap?launch_id=... honors exact launch matching
        h_ok = self.handler()
        h_ok._api_get_api_v2_sessions_recap(urlparse("/api/v2/sessions/recap?launch_id=lid-both"))
        self.assertEqual(h_ok.responses[0][0], 200)
        with self.assertRaises(NotFound):
            h_miss = self.handler()
            h_miss._api_get_api_v2_sessions_recap(urlparse("/api/v2/sessions/recap?launch_id=lid-other"))

        # 2. History off -> explicit save protection STILL creates Vault snapshot, omitting launch_id
        self.sse.LAST_SESSION_RECAP.clear()
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "PC Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={
                "track_session_history": False,
                "save_management_enabled": True,
                "backup_on_close": False,
                "save_vault_enabled": True,
                "save_vault_on_close": True,
            },
        ))
        self._seed_running(launch_id="lid-no-hist", game_name="PC Game")
        with mock.patch("webapp_state.JOB_MANAGER", None):
            self._finish(launch_id="lid-no-hist")
        self.assertIsNone(self.sse.last_session_recap())
        # Snapshot WAS created, but launch_id was NOT persisted!
        self.assertEqual(len(sv.list_snapshots(Path(DATA).parent, game_id=gid)), 2)
        self.assertIsNone(sv.find_snapshot_for_launch(Path(DATA).parent, gid, "lid-no-hist"))

        # 3. save_management_enabled=False -> neither ZIP nor Vault runs
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "PC Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={
                "track_session_history": True,
                "save_management_enabled": False,
                "backup_on_close": True,
                "save_vault_enabled": True,
                "save_vault_on_close": True,
            },
        ))
        self._seed_running(launch_id="lid-optout", game_name="PC Game")
        with mock.patch("webapp_state.JOB_MANAGER", None):
            self._finish(launch_id="lid-optout")
        recap_off = self.sse.last_session_recap()
        self.assertEqual(recap_off["vault"]["status"], "off")
        self.assertEqual(recap_off["zip_backup"]["status"], "off")
        self.assertEqual(len(sv.list_snapshots(Path(DATA).parent, game_id=gid)), 2)

        # 4. Timed-out / unreliable exit skips automatic file operations
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "PC Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={
                "track_session_history": True,
                "save_management_enabled": True,
                "backup_on_close": True,
                "save_vault_enabled": True,
                "save_vault_on_close": True,
            },
        ))
        self._seed_running(launch_id="lid-timeout", game_name="PC Game")
        with mock.patch("webapp_state.JOB_MANAGER", None), mock.patch(
            "webapp_state.wait_for_exit", return_value=(0, True)
        ):
            self._finish(launch_id="lid-timeout")
        recap_to = self.sse.last_session_recap()
        self.assertEqual(recap_to["vault"]["status"], "skipped")
        self.assertEqual(recap_to["zip_backup"]["status"], "skipped")
        self.assertEqual(len(sv.list_snapshots(Path(DATA).parent, game_id=gid)), 2)

    def test_recap_on_close_edge_cases_async_job_and_sse_helpers(self):
        import time
        import job_manager
        from api_errors import Conflict, VaultNoSaves
        from openbox import DATA
        from pkg.parity import parity_save_vault as sv
        from pkg.state import launch as launch_mod
        from pkg.state.registry import clear_save_ops, release_save_op, try_reserve_save_op

        clear_save_ops()
        self.addCleanup(clear_save_ops)
        save_dir = Path(DATA).parent / "pc_saves_edges"
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "slot1.sav").write_bytes(b"EDGE-SAVE-1")
        self.addCleanup(lambda: __import__("shutil").rmtree(save_dir, ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(Path(DATA).parent / "save-vault", ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(Path(DATA).parent / "save-backups", ignore_errors=True))

        # 1. SSE recap helpers: clear, mismatch, match, quick_resume off, resume_status error, from_this=True
        self.sse.clear_session_recap()
        self.assertIsNone(self.sse.last_session_recap())
        self.assertFalse(self.sse.update_session_recap_for_launch("", lambda r: None))
        self.assertFalse(self.sse.update_session_recap_for_launch("lid-missing", lambda r: None))
        self.sse.store_session_recap({"launch_id": "lid-upd", "vault": {"status": "running"}})
        self.assertFalse(self.sse.update_session_recap_for_launch("lid-other", lambda r: None))
        self.assertTrue(self.sse.update_session_recap_for_launch("lid-upd", lambda r: r.__setitem__("vault", {"status": "saved"})))
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "saved")
        self.sse.clear_session_recap()

        cp_off = self.sse._build_checkpoint_outcome(Path(DATA).parent, "g1", "lid-1", game={"game_id": "g1"}, settings={"quick_resume_enabled": False})
        self.assertEqual(cp_off["status"], "off")
        with mock.patch("pkg.parity.parity_resume.resume_status", side_effect=OSError("bad")):
            cp_err = self.sse._build_checkpoint_outcome(Path(DATA).parent, "g1", "lid-1", game={"game_id": "g1"}, settings={"quick_resume_enabled": True})
            self.assertEqual(cp_err["status"], "off")
        with mock.patch("pkg.parity.parity_resume.resume_status", return_value={"enabled": True, "capable": True, "available": True, "stale": False, "state": {"capture_id": "cap-1", "captured_at": "2026-01-02T00:00:00Z", "launch_id": "lid-1"}}):
            cp_saved = self.sse._build_checkpoint_outcome(Path(DATA).parent, "g1", "lid-1", game={"game_id": "g1"}, settings={"quick_resume_enabled": True})
            self.assertEqual(cp_saved["status"], "saved")
            self.assertTrue(cp_saved["from_this_launch"])
        with mock.patch("pkg.parity.parity_resume.resume_status", return_value={"enabled": True, "capable": True, "available": False, "stale": False, "state": {}}):
            cp_none = self.sse._build_checkpoint_outcome(Path(DATA).parent, "g1", "lid-1", game={"game_id": "g1"}, settings={"quick_resume_enabled": True})
            self.assertEqual(cp_none["status"], "no_saves")

        # 1b. exit_kind & timed_out parity across clean/failed/signaled/timed_out/explicit outcomes
        base_kw = dict(
            launch_id="lid-k",
            session={"game": "G", "started": "2026-01-01T00:00:00"},
            game={"game_id": "g1", "name": "G", "platform": "PC"},
            game_before=None,
            seconds=1,
            stopped_at="2026-01-01T00:00:01",
            data_parent=Path(DATA).parent,
            baseline=None,
        )
        r_clean = self.sse.build_session_recap(exit_code=0, **base_kw)
        self.assertEqual(r_clean["exit_kind"], "clean")
        self.assertFalse(r_clean["timed_out"])
        r_fail = self.sse.build_session_recap(exit_code=2, **base_kw)
        self.assertEqual(r_fail["exit_kind"], "failed")
        r_sig = self.sse.build_session_recap(exit_code=-9, **base_kw)
        self.assertEqual(r_sig["exit_kind"], "signaled")
        r_to = self.sse.build_session_recap(exit_code=-1, timed_out=True, **base_kw)
        self.assertEqual(r_to["exit_kind"], "timed_out")
        self.assertTrue(r_to["timed_out"])
        self.assertTrue(r_to["partial"])
        r_exp = self.sse.build_session_recap(exit_code=0, exit_kind="tracked_close", **base_kw)
        self.assertEqual(r_exp["exit_kind"], "tracked_close")

        # 2. _reserve_launch blocks relaunch while finalizing_backup is held (409 SAVE_OPERATION_IN_PROGRESS)
        tok_blk, _ = try_reserve_save_op("g-blk", "finalizing_backup", launch_id="lid-fin", label="Finishing backup")
        try:
            with self.assertRaises(Conflict) as err_blk:
                launch_mod._reserve_launch("g-blk", "lid-new", game_name="Game")
            self.assertEqual(err_blk.exception.code, "SAVE_OPERATION_IN_PROGRESS")
        finally:
            release_save_op("g-blk", tok_blk)

        # 3. Deleted game before finish -> skipped
        self.STATE_STORE.save(_fresh_state(
            games=[{"name": "Gone Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        gid = self._seed_running(launch_id="lid-del", game_name="Gone Game")
        self.STATE_STORE.save(_fresh_state(
            games=[],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        with mock.patch("webapp_state.JOB_MANAGER", None):
            self._finish(launch_id="lid-del")
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "skipped")
        self.assertEqual(self.sse.last_session_recap()["zip_backup"]["status"], "skipped")

        # 4. Changed save_paths during session -> skipped
        other_dir = Path(DATA).parent / "pc_saves_other"
        other_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(other_dir, ignore_errors=True))
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "Edge Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        self._seed_running(launch_id="lid-chg", game_name="Edge Game")

        def _mutate_paths_mid_session(_proc, _game, _settings):
            self.STATE_STORE.save(_fresh_state(
                games=[{"game_id": gid, "name": "Edge Game", "path": "/bin/true", "save_paths": [str(other_dir)]}],
                settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
            ))
            return 0

        with mock.patch("webapp_state.JOB_MANAGER", None), mock.patch(
            "webapp_state.wait_for_exit", side_effect=_mutate_paths_mid_session
        ):
            self._finish(launch_id="lid-chg")
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "skipped")
        self.assertEqual(self.sse.last_session_recap()["zip_backup"]["status"], "skipped")

        # 5. Competing active save op -> skipped
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "Edge Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        self._seed_running(launch_id="lid-busy", game_name="Edge Game")
        tok_busy, _ = try_reserve_save_op(gid, "restoring_saves", label="Restoring", block_if_running=False)
        self.assertIsNotNone(tok_busy)
        try:
            with mock.patch("webapp_state.JOB_MANAGER", None):
                self._finish(launch_id="lid-busy")
            self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "skipped")
            self.assertEqual(self.sse.last_session_recap()["zip_backup"]["status"], "skipped")
        finally:
            release_save_op(gid, tok_busy)

        # 6. Empty save_paths -> zip no_saves; VaultNoSaves & error without JOB_MANAGER
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "Edge Game", "path": "/bin/true", "save_paths": []}],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        self._seed_running(launch_id="lid-empty", game_name="Edge Game")
        with mock.patch("webapp_state.JOB_MANAGER", None):
            self._finish(launch_id="lid-empty")
        self.assertEqual(self.sse.last_session_recap()["zip_backup"]["status"], "no_saves")
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "no_saves")

        # 7. ZIP FileNotFoundError / PermissionError / OSError & Vault RuntimeError without JOB_MANAGER
        self.STATE_STORE.save(_fresh_state(
            games=[{"game_id": gid, "name": "Edge Game", "path": "/bin/true", "save_paths": [str(save_dir)]}],
            settings={"track_session_history": True, "backup_on_close": True, "save_vault_on_close": True},
        ))
        for exc_cls, expected in ((FileNotFoundError, "no_saves"), (PermissionError, "skipped"), (OSError, "failed")):
            self._seed_running(launch_id=f"lid-zip-{expected}", game_name="Edge Game")
            with (
                mock.patch("webapp_state.JOB_MANAGER", None),
                mock.patch("pkg.state.launch.backup_saves", side_effect=exc_cls("zip fault")),
                mock.patch("pkg.parity.parity_save_vault.create_snapshot", side_effect=RuntimeError("vault fault")),
            ):
                self._finish(launch_id=f"lid-zip-{expected}")
            self.assertEqual(self.sse.last_session_recap()["zip_backup"]["status"], expected)
            self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "failed")

        # 8. Async JOB_MANAGER path: saved -> updates recap, VaultNoSaves, and exception
        jm = job_manager.JobManager(max_workers=1)
        self.addCleanup(lambda: jm.shutdown(wait=True))

        def _wait_all(job_id):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                snap = jm.snapshot(f"save-vault-snapshot:{gid}")
                if snap.get("job_id") == job_id and snap.get("state") in {"done", "error", "cancelled", "partial"}:
                    return snap
                time.sleep(0.02)
            self.fail(f"job {job_id} did not finish")

        self._seed_running(launch_id="lid-jm-ok", game_name="Edge Game")
        with mock.patch("webapp_state.JOB_MANAGER", jm):
            self._finish(launch_id="lid-jm-ok")
        jid_ok = self.sse.last_session_recap()["vault"]["job_id"]
        self.assertIsNotNone(jid_ok)
        _wait_all(jid_ok)
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "saved")
        from pkg.state.operations import get_operation_service
        vault_op = get_operation_service().get(jid_ok)
        self.assertEqual(vault_op["input"], {"game_id": gid, "trigger": "session_close", "launch_id": "lid-jm-ok"})
        self.assertEqual(vault_op["current"], 1)
        self.assertEqual(vault_op["total"], 1)
        self.assertEqual(vault_op["message"], "Backing up saves to Vault")
        hist_row = self.load_state()["history"][-1]
        self.assertEqual(hist_row["outcome"], "clean")
        self.assertFalse(hist_row["timed_out"])
        self.assertIn("stopped", hist_row)
        self.assertIn("platform", hist_row)

        # session_recap_from_history joins Vault snapshot strictly by (game_id, launch_id)
        rec_hist = self.sse.session_recap_from_history(self.load_state())
        self.assertEqual(rec_hist["vault"]["status"], "saved")
        with mock.patch.object(sv, "find_snapshot_for_launch", side_effect=RuntimeError("db err")):
            rec_hist_err = self.sse.session_recap_from_history(self.load_state())
            self.assertEqual(rec_hist_err["vault"]["status"], "unknown")

        self._seed_running(launch_id="lid-jm-nosaves", game_name="Edge Game")
        with (
            mock.patch("webapp_state.JOB_MANAGER", jm),
            mock.patch("pkg.parity.parity_save_vault.create_snapshot", side_effect=VaultNoSaves("none")),
        ):
            self._finish(launch_id="lid-jm-nosaves")
        _wait_all(self.sse.last_session_recap()["vault"]["job_id"])
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "no_saves")

        self._seed_running(launch_id="lid-jm-fail", game_name="Edge Game")
        with (
            mock.patch("webapp_state.JOB_MANAGER", jm),
            mock.patch("pkg.parity.parity_save_vault.create_snapshot", side_effect=RuntimeError("disk full")),
        ):
            self._finish(launch_id="lid-jm-fail")
        _wait_all(self.sse.last_session_recap()["vault"]["job_id"])
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "failed")

        # 9. Reservation MUST be released when jm.submit raises OR reuses an already-running job
        from pkg.state.registry import active_save_op

        self._seed_running(launch_id="lid-jm-suberr", game_name="Edge Game")
        with (
            mock.patch("webapp_state.JOB_MANAGER", jm),
            mock.patch.object(jm, "submit", side_effect=RuntimeError("queue full")),
        ):
            self._finish(launch_id="lid-jm-suberr")
        self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "failed")
        self.assertIsNone(active_save_op(gid))

        import threading
        hold_ev = threading.Event()
        entered_ev = threading.Event()

        def _hold_job(_ctx):
            entered_ev.set()
            hold_ev.wait(3.0)
            return {"snapshot_id": "pre-existing"}

        existing = jm.submit(f"save-vault-snapshot:{gid}", _hold_job)
        self.assertTrue(entered_ev.wait(2.0))
        try:
            self._seed_running(launch_id="lid-jm-reused", game_name="Edge Game")
            with mock.patch("webapp_state.JOB_MANAGER", jm):
                self._finish(launch_id="lid-jm-reused")
            # Reused pre-existing job MUST NOT leak SAVE_OPERATIONS[gid]
            self.assertIsNone(active_save_op(gid))
            self.assertEqual(self.sse.last_session_recap()["vault"]["status"], "skipped")
        finally:
            hold_ev.set()
            _wait_all(existing["job_id"])

        # 10. History outcome classification for non-zero failed, negative signaled, and timed_out exits
        for code_ret, expected_outcome, expected_to in (
            (1, "failed", False),
            (-9, "signaled", False),
            ((0, True), "timed_out", True),
        ):
            self._seed_running(launch_id=f"lid-out-{expected_outcome}", game_name="Edge Game")
            with (
                mock.patch("webapp_state.JOB_MANAGER", None),
                mock.patch("webapp_state.wait_for_exit", return_value=code_ret),
            ):
                self._finish(launch_id=f"lid-out-{expected_outcome}")
            row = self.load_state()["history"][-1]
            self.assertEqual(row["outcome"], expected_outcome)
            self.assertEqual(row["timed_out"], expected_to)
            self.assertTrue(bool(row["stopped"]))


if __name__ == "__main__":
    unittest.main()
