"""Quick Resume v2 route tests — real HTTP boundary (T1-core + 3.2 Package B4)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


class ResumeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.previous_data_dir = os.environ.get("OPENBOX_DATA_DIR")
        os.environ["OPENBOX_DATA_DIR"] = cls.tempdir.name
        import openbox
        import web_app
        from pkg.parity import parity_emulator_defs as defs
        from state_store import JsonStateStore

        cls.openbox = openbox
        cls.web_app = web_app
        cls.defs = defs
        cls.previous_store = openbox.STATE_STORE
        cls.previous_data = openbox.DATA
        cls.data_path = Path(cls.tempdir.name) / "library.json"
        openbox.DATA = cls.data_path
        openbox.STATE_STORE = JsonStateStore(cls.data_path)
        import webapp_state
        from pkg.state import _deps

        cls.previous_deps = {
            name: _deps.get(name) for name in ("DATA", "STATE_STORE")
        }
        cls.previous_ws = (webapp_state.DATA, webapp_state.STATE_STORE)
        webapp_state.DATA = cls.data_path
        webapp_state.STATE_STORE = openbox.STATE_STORE
        _deps.register("DATA", cls.data_path)
        _deps.register("STATE_STORE", openbox.STATE_STORE)
        web_app.TOKEN = "resume-http-token"
        cls.adapter = {
            "adapter_id": "t1-http-ra",
            "emulator_id": "org.libretro.RetroArch",
            "label": "FakeRA",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": sys.executable,
            "flatpak_app_id": "",
            "startup_args": ["-L", "{retroarch_core}", "{path}"],
            "retroarch_core": "snes9x_libretro.so",
            "executable_patterns": [],
            "state": {
                "kind": "retroarch",
                "template": ["--appendconfig", "{state_config}"],
                "capture": ["--appendconfig", "{state_config}"],
                "glob": ["*.state*"],
            },
        }
        cls.unsafe_adapter = dict(cls.adapter)
        cls.unsafe_adapter["adapter_id"] = "t1-http-unsafe"
        cls.unsafe_adapter["state"] = {
            "kind": "retroarch",
            "template": ["-s", "{state_path}", "--appendconfig", "{state_config}"],
            "capture": ["--appendconfig", "{state_config}"],
            "glob": ["*.state*"],
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-http-ra"] = cls.adapter
        registry["by_adapter_id"]["t1-http-unsafe"] = cls.unsafe_adapter
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), web_app.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.defs._registry()["by_adapter_id"].pop("t1-http-ra", None)
        cls.defs._registry()["by_adapter_id"].pop("t1-http-unsafe", None)
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.openbox.STATE_STORE = cls.previous_store
        cls.openbox.DATA = cls.previous_data
        import webapp_state
        from pkg.state import _deps

        webapp_state.DATA, webapp_state.STATE_STORE = cls.previous_ws
        for name, value in cls.previous_deps.items():
            if value is None:
                _deps._REGISTRY.pop(name, None)
            else:
                _deps.register(name, value)
        cls.tempdir.cleanup()
        if cls.previous_data_dir is None:
            os.environ.pop("OPENBOX_DATA_DIR", None)
        else:
            os.environ["OPENBOX_DATA_DIR"] = cls.previous_data_dir

    def setUp(self):
        from pkg.parity import parity_resume
        from pkg.state.registry import PENDING_LAUNCHES, PROCESSES, RUNNING

        self.rom = Path(self.tempdir.name) / "rom.sfc"
        self.rom.write_bytes(b"rom")
        self.openbox.save_state({
            "games": [{
                "game_id": "g-http",
                "name": "HTTP Game",
                "path": str(self.rom),
                "platform": "SNES",
                "emulator_adapter_id": "t1-http-ra",
            }],
            "profiles": {},
            "history": [],
            "settings": {},
            "playlists": [],
            "active_sessions": [],
        })
        self.game_id = self.openbox.load_state()["games"][0]["game_id"]
        shutil.rmtree(parity_resume.resume_root(self.tempdir.name), ignore_errors=True)
        RUNNING.clear()
        PROCESSES.clear()
        PENDING_LAUNCHES.clear()

    def tearDown(self):
        from pkg.state.registry import PENDING_LAUNCHES, PROCESSES, RUNNING

        RUNNING.clear()
        PROCESSES.clear()
        PENDING_LAUNCHES.clear()

    def request(self, method, path, payload=None, token="resume-http-token"):
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json", **({"X-OpenBox-Token": token} if token else {})},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read())
            finally:
                error.close()

    def _plant_state(self, version=None, capture_id="capture-http-1", data=b"state-bytes", slot="", adapter_id="t1-http-ra"):
        from pkg.parity import parity_resume

        sdir = parity_resume.state_dir_for({"game_id": self.game_id}, Path(self.tempdir.name))
        gen_rel = f"generations/{capture_id}.state"
        gen_path = sdir / gen_rel
        gen_path.parent.mkdir(parents=True, exist_ok=True)
        gen_path.write_bytes(data)
        meta = {
            "schema_version": 2,
            "game_id": self.game_id,
            "adapter_id": adapter_id,
            "emulator_version": version or parity_resume.emulator_fingerprint(self.adapter),
            "kind": "retroarch",
            "slot": slot,
            "capture_id": capture_id,
            "file": gen_rel,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "captured_at": "2026-09-12T00:00:00",
        }
        (sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        return gen_path

    def test_status_requires_auth(self):
        status, _payload = self.request("GET", f"/api/v2/resume/status?game_id={self.game_id}", token=None)
        self.assertEqual(status, 403)

    def test_status_reports_capability_and_state(self):
        status, payload = self.request("GET", f"/api/v2/resume/status?game_id={self.game_id}")
        self.assertEqual(status, 200)
        self.assertTrue(payload["capable"])
        self.assertTrue(payload["enabled"])
        self.assertFalse(payload["available"])
        self.assertEqual(payload["kind"], "retroarch")

        self._plant_state()
        status, payload = self.request("GET", f"/api/v2/resume/status?game_id={self.game_id}")
        self.assertEqual(status, 200)
        self.assertTrue(payload["available"])
        self.assertFalse(payload["stale"])
        self.assertEqual(payload["state"]["capture_id"], "capture-http-1")

    def test_resume_slot_validates_and_persists(self):
        status, payload = self.request("POST", "/api/v2/resume/slot", {"game_id": self.game_id, "slot": "bad slot!"})
        self.assertEqual(status, 400, payload)
        self.assertIn("slot", payload.get("error", "").casefold())

        status, payload = self.request("POST", "/api/v2/resume/slot", {"game_id": self.game_id, "slot": "hardcore_2"})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["slot"], "hardcore_2")
        stored = self.openbox.load_state()["games"][0]
        self.assertEqual(stored["resume_slot"], "hardcore_2")
        status, state = self.request("GET", "/api/v2/library")
        self.assertEqual(status, 200)
        projected = next(game for game in state["games"] if game["game_id"] == self.game_id)
        self.assertEqual(projected["resume_slot"], "hardcore_2")

        status, payload = self.request("POST", "/api/v2/resume/slot", {"game_id": self.game_id, "slot": ""})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["slot"], "")
        stored = self.openbox.load_state()["games"][0]
        self.assertNotIn("resume_slot", stored)

    def test_status_unknown_game_400(self):
        status, _payload = self.request("GET", "/api/v2/resume/status?game_id=nope")
        self.assertEqual(status, 400)

    def test_status_missing_id_400(self):
        status, _payload = self.request("GET", "/api/v2/resume/status")
        self.assertEqual(status, 400)

    def test_resume_launches_with_safe_appendconfig_and_expected_capture_id(self):
        self._plant_state(capture_id="capture-ok-1", data=b"CHECKPOINT-1")
        process = MagicMock(pid=987)
        process.poll.return_value = None
        with patch("pkg.state.launch.subprocess.Popen", return_value=process) as popen, patch(
            "pkg.state.launch.threading", MagicMock()
        ):
            status, payload = self.request(
                "POST", "/api/v2/resume",
                {"game_id": self.game_id, "expected_capture_id": "capture-ok-1"},
            )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["resumed_from_state"])
        self.assertEqual(payload["capture_id"], "capture-ok-1")
        argv = popen.call_args.args[0]
        self.assertNotIn("-s", argv)
        self.assertIn("--appendconfig", argv)
        cfg_text = Path(argv[argv.index("--appendconfig") + 1]).read_text(encoding="utf-8")
        self.assertIn('savestate_auto_load = "true"', cfg_text)
        self.assertNotIn("network_cmd_enable", cfg_text)

    def test_resume_legacy_client_without_expected_capture_id_still_valid(self):
        self._plant_state(capture_id="capture-legacy")
        process = MagicMock(pid=989)
        process.poll.return_value = None
        with patch("pkg.state.launch.subprocess.Popen", return_value=process), patch(
            "pkg.state.launch.threading", MagicMock()
        ):
            status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 200, payload)

    def test_resume_expected_capture_id_mismatch_409_without_spawning(self):
        self._plant_state(capture_id="capture-new")
        with patch("pkg.state.launch.subprocess.Popen") as popen:
            status, payload = self.request(
                "POST", "/api/v2/resume",
                {"game_id": self.game_id, "expected_capture_id": "capture-old"},
            )
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["code"], "RESUME_CAPTURE_CHANGED")
        popen.assert_not_called()

        # Invalid non-string expected_capture_id -> 400
        status, payload = self.request(
            "POST", "/api/v2/resume",
            {"game_id": self.game_id, "expected_capture_id": 123},
        )
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "RESUME_CAPTURE_ID_INVALID")

        # Null expected_capture_id behaves like omitted
        process = MagicMock(pid=990)
        process.poll.return_value = None
        with patch("pkg.state.launch.subprocess.Popen", return_value=process), patch(
            "pkg.state.launch.threading", MagicMock()
        ):
            status, payload = self.request(
                "POST", "/api/v2/resume",
                {"game_id": self.game_id, "expected_capture_id": None},
            )
        self.assertEqual(status, 200, payload)

    def test_resume_under_reservation_race_errors_mapped_cleanly(self):
        from pkg.parity.parity_resume import ResumeError

        self._plant_state(capture_id="capture-race")
        for exc, expected_status, expected_code in [
            (ResumeError(409, "RESUME_CAPTURE_CHANGED", "capture-changed", "changed"), 409, "RESUME_CAPTURE_CHANGED"),
            (ResumeError(404, "RESUME_STATE_MISSING", "missing", "gone"), 404, "RESUME_STATE_MISSING"),
            (ResumeError(400, "RESUME_UNSAFE_TEMPLATE", "unsafe", "unsafe"), 400, "RESUME_UNSAFE_TEMPLATE"),
            (FileNotFoundError("vanished"), 404, "RESUME_STATE_MISSING"),
        ]:
            with patch("handlers.resume.start_game", side_effect=exc):
                status, payload = self.request(
                    "POST", "/api/v2/resume",
                    {"game_id": self.game_id, "expected_capture_id": "capture-race"},
                )
            self.assertEqual(status, expected_status, payload)
            self.assertEqual(payload["code"], expected_code)

    def test_moments_resume_independent_of_rolling_state_and_never_falls_back(self):
        from pkg.parity import parity_resume

        self._plant_state(capture_id="capture-roll", data=b"ROLLING-STATE")
        # Create a moment capturing an immutable snapshot of ROLLING-STATE
        status, created = self.request(
            "POST", "/api/v2/moments",
            {"game_id": self.game_id, "note": "boss door", "capture": False},
        )
        self.assertEqual(status, 201, created)
        moment_id = created["item"]["moment_id"]
        self.assertTrue(created["item"]["resume_state"]["immutable"])

        # Discard the rolling state completely!
        status, _ = self.request("POST", "/api/v2/resume/discard", {"game_id": self.game_id})
        self.assertEqual(status, 200)
        status, st = self.request("GET", f"/api/v2/resume/status?game_id={self.game_id}")
        self.assertFalse(st["available"])

        # Resuming the Moment MUST STILL SUCCEED independently of rolling state!
        process = MagicMock(pid=995)
        process.poll.return_value = None
        with patch("pkg.state.launch.subprocess.Popen", return_value=process), patch(
            "pkg.state.launch.threading", MagicMock()
        ):
            status, body = self.request("POST", "/api/v2/moments/resume", {"moment_id": moment_id})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["resumed_from_state"])
        sdir = parity_resume.state_dir_for({"game_id": self.game_id}, Path(self.tempdir.name))
        self.assertEqual((sdir / "rom.state.auto").read_bytes(), b"ROLLING-STATE")

        # Now delete the Moment snapshot while a rolling state EXISTS -> MUST NOT fall back to rolling!
        self._plant_state(capture_id="capture-newer", data=b"NEWER-ROLLING")
        (sdir / created["item"]["resume_state"]["file"]).unlink()
        with patch("pkg.state.launch.subprocess.Popen") as popen:
            status, body = self.request("POST", "/api/v2/moments/resume", {"moment_id": moment_id})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "MOMENT_RESUME_MISSING")
        popen.assert_not_called()

    def test_resume_swapped_corrupt_file_409_without_spawning(self):
        gen = self._plant_state(capture_id="capture-c1", data=b"GOOD-BYTES")
        gen.write_bytes(b"TAMPERED!!")
        with patch("pkg.state.launch.subprocess.Popen") as popen:
            status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["code"], "RESUME_STATE_CORRUPT")
        popen.assert_not_called()

    def test_resume_hardcore_restricted_409_without_spawning(self):
        self._plant_state()
        state = self.openbox.load_state()
        state["settings"] = {"ra_hardcore": True}
        self.openbox.save_state(state)
        with patch("pkg.state.launch.subprocess.Popen") as popen:
            status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["code"], "RESUME_HARDCORE_RESTRICTED")
        popen.assert_not_called()

    def test_resume_unsafe_legacy_dash_s_400_without_spawning(self):
        state = self.openbox.load_state()
        state["games"][0]["emulator_adapter_id"] = "t1-http-unsafe"
        self.openbox.save_state(state)
        self._plant_state(adapter_id="t1-http-unsafe")
        with patch("pkg.state.launch.subprocess.Popen") as popen:
            status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "RESUME_UNSAFE_TEMPLATE")
        popen.assert_not_called()

    def test_resume_missing_drive_path_400(self):
        self._plant_state()
        self.rom.unlink()
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 400, payload)
        self.assertEqual(payload["code"], "RESUME_PATH_MISSING")

    def test_resume_missing_state_404(self):
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 404)
        self.assertEqual(payload["code"], "RESUME_STATE_MISSING")

    def test_resume_stale_409_then_allow_stale(self):
        self._plant_state(version="ancient")
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "RESUME_STATE_STALE")

        process = MagicMock(pid=988)
        process.poll.return_value = None
        with patch("pkg.state.launch.subprocess.Popen", return_value=process), patch(
            "pkg.state.launch.threading", MagicMock()
        ):
            status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id, "allow_stale": True})
        self.assertEqual(status, 200, payload)

    def test_resume_conflict_when_running_409(self):
        from pkg.state.registry import RUNNING

        self._plant_state()
        RUNNING["other"] = {"stable_game_id": self.game_id, "game": "HTTP Game"}
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "LAUNCH_ALREADY_ACTIVE")

    def test_resume_disabled_400(self):
        self._plant_state()
        state = self.openbox.load_state()
        state["settings"] = {"quick_resume_enabled": False}
        self.openbox.save_state(state)
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": self.game_id})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "QUICK_RESUME_DISABLED")

    def test_resume_unsupported_adapter_400(self):
        state = self.openbox.load_state()
        state["games"].append({"game_id": "g-plain", "name": "Plain", "path": str(self.rom), "platform": "None", "emulator_adapter_id": ""})
        self.openbox.save_state(state)
        plain_id = self.openbox.load_state()["games"][1]["game_id"]
        self._plant_state()
        status, payload = self.request("POST", "/api/v2/resume", {"game_id": plain_id})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "RESUME_UNSUPPORTED")

    def test_discard_clears_state_without_touching_moments(self):
        from pkg.parity import parity_resume

        self._plant_state()
        sdir = parity_resume.state_dir_for({"game_id": self.game_id}, Path(self.tempdir.name))
        moment = sdir / "moments" / "m1.state"
        moment.parent.mkdir(parents=True, exist_ok=True)
        moment.write_bytes(b"IMMUTABLE-MOMENT")

        status, payload = self.request("POST", "/api/v2/resume/discard", {"game_id": self.game_id})
        self.assertEqual(status, 200)
        self.assertTrue(payload["discarded"])
        status, _payload = self.request("GET", f"/api/v2/resume/status?game_id={self.game_id}")
        self.assertFalse(_payload["available"])
        self.assertTrue(moment.is_file())

    def test_discard_without_state_404(self):
        status, payload = self.request("POST", "/api/v2/resume/discard", {"game_id": self.game_id})
        self.assertEqual(status, 404)
        self.assertEqual(payload["code"], "RESUME_STATE_MISSING")

    def test_routes_in_tables(self):
        from routes import GET_TABLE, POST_TABLE

        self.assertEqual(GET_TABLE["/api/v2/resume/status"], "handlers.resume.resume_status")
        self.assertEqual(POST_TABLE["/api/v2/resume"], "handlers.resume.resume_launch")
        self.assertEqual(POST_TABLE["/api/v2/resume/discard"], "handlers.resume.resume_discard")


if __name__ == "__main__":
    unittest.main()
