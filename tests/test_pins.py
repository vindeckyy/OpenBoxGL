"""Continue shelf pins API, schema-7 3.1 compatibility, and Moments bookmark tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import openbox  # noqa: E402
import webapp_state  # noqa: E402
from api_errors import BadRequest, Conflict, NotFound  # noqa: E402
from handlers import moments, pins  # noqa: E402
from pkg.state import _deps  # noqa: E402
from pkg.state.cache import _build_public_state  # noqa: E402
from state_store import JsonStateStore  # noqa: E402


class _Handler:
    def __init__(self):
        self.responses = []

    def authorized(self):
        return True

    def handle_unauthorized(self):
        self.responses.append((403, {"error": "unauthorized"}))

    def send_json(self, status, payload):
        self.responses.append((status, payload))


class PinsAndBookmarksTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.data_path = self.root / "library.json"
        self.store = JsonStateStore(self.data_path)
        self.previous_openbox = (openbox.DATA, openbox.STATE_STORE)
        self.previous_webapp = (webapp_state.DATA, webapp_state.STATE_STORE)
        self.previous_deps = {name: _deps.get(name) for name in ("DATA", "STATE_STORE")}
        openbox.DATA = self.data_path
        openbox.STATE_STORE = self.store
        webapp_state.DATA = self.data_path
        webapp_state.STATE_STORE = self.store
        _deps.register("DATA", self.data_path)
        _deps.register("STATE_STORE", self.store)

        games = []
        for idx in range(1, 5):
            rom = self.root / f"game{idx}.sfc"
            rom.write_bytes(b"rom")
            games.append({
                "game_id": f"g-{idx}",
                "name": f"Game {idx}",
                "platform": "SNES",
                "path": str(rom),
                "emulator_adapter_id": "retroarch-snes",
                "screenshots": [],
            })
        openbox.save_state({
            "games": games,
            "profiles": {},
            "history": [],
            "settings": {"quick_resume_enabled": True, "moments_autocapture": True},
            "playlists": [],
            "active_sessions": [],
            "ui_state": {
                "milestones_seen": ["first_play"],
                "custom_31_key": {"keep": True},
            },
        })
        saved_games = openbox.load_state()["games"]
        self.g1, self.g2, self.g3, self.g4 = [g["game_id"] for g in saved_games]
        webapp_state.CACHE_EPOCH._invalidate_all()

    def tearDown(self):
        openbox.DATA, openbox.STATE_STORE = self.previous_openbox
        webapp_state.DATA, webapp_state.STATE_STORE = self.previous_webapp
        for name, value in self.previous_deps.items():
            if value is None:
                _deps._REGISTRY.pop(name, None)
            else:
                _deps.register(name, value)
        self.tempdir.cleanup()

    def _pin(self, payload):
        handler = _Handler()
        pins.library_pins(handler, payload)
        self.assertEqual(handler.responses[-1][0], 200, handler.responses)
        return handler.responses[-1][1]

    def _create_moment(self, game_id, **extra):
        handler = _Handler()
        body = {"game_id": game_id, "capture": False, "resume_state": False, **extra}
        moments.moments_create(handler, body)
        self.assertEqual(handler.responses[-1][0], 201, handler.responses)
        return handler.responses[-1][1]["item"]

    def test_missing_continue_shelf_defaults_to_revision_0_empty_pins(self):
        pub = _build_public_state()
        self.assertEqual(pub["continue_shelf"], {"revision": 0, "pins": []})

    def test_pin_unpin_noop_full_replace_conflict_and_validation(self):
        # 400 malformed inputs
        for bad in (
            {"action": "bogus", "game_id": self.g1, "expected_revision": 0},
            {"action": "pin", "game_id": "", "expected_revision": 0},
            {"action": "pin", "game_id": 123, "expected_revision": 0},
            {"action": "pin", "game_id": self.g1},
            {"action": "pin", "game_id": self.g1, "expected_revision": -1},
            {"action": "pin", "game_id": self.g1, "expected_revision": True},
            {"action": "pin", "game_id": self.g1, "expected_revision": 0, "moment_id": 42},
            {"action": "pin", "game_id": self.g1, "expected_revision": 0, "replace_game_id": self.g1},
            {"action": "unpin", "game_id": self.g1, "expected_revision": 0, "replace_game_id": self.g2},
        ):
            with self.assertRaises(BadRequest):
                pins.library_pins(_Handler(), bad)

        # 404 missing game
        with self.assertRaises(NotFound) as ctx:
            pins.library_pins(_Handler(), {"action": "pin", "game_id": "g-missing", "expected_revision": 0})
        self.assertEqual(ctx.exception.code, "GAME_NOT_FOUND")

        # 404 mismatched moment ownership
        m2 = self._create_moment(self.g2, note="Game 2 reminder")
        with self.assertRaises(NotFound) as ctx:
            pins.library_pins(_Handler(), {
                "action": "pin",
                "game_id": self.g1,
                "moment_id": m2["moment_id"],
                "expected_revision": 0,
            })
        self.assertEqual(ctx.exception.code, "MOMENT_NOT_FOUND")

        # Pin 1 -> revision 1, broadcasts SSE state.changed
        with patch.object(pins, "broadcast_event") as mock_sse:
            res1 = self._pin({"action": "pin", "game_id": self.g1, "expected_revision": 0})
            self.assertEqual(res1["continue_shelf"], {"revision": 1, "pins": [{"game_id": self.g1}]})
            mock_sse.assert_called_once()
            self.assertEqual(mock_sse.call_args[0][0], "state.changed")

        # Identical no-op -> 200 without incrementing revision, writing, or SSE
        with patch.object(pins, "broadcast_event") as mock_sse, patch.object(pins, "transact_state") as mock_tx:
            noop = self._pin({"action": "pin", "game_id": self.g1, "expected_revision": 1})
            self.assertEqual(noop["continue_shelf"], {"revision": 1, "pins": [{"game_id": self.g1}]})
            mock_sse.assert_not_called()
            mock_tx.assert_not_called()

        # Unpin an unpinned game -> 200 no-op
        with patch.object(pins, "broadcast_event") as mock_sse, patch.object(pins, "transact_state") as mock_tx:
            noop_unpin = self._pin({"action": "unpin", "game_id": self.g4, "expected_revision": 1})
            self.assertEqual(noop_unpin["continue_shelf"]["revision"], 1)
            mock_sse.assert_not_called()
            mock_tx.assert_not_called()

        # Stale revision -> 409 PIN_REVISION_CONFLICT
        with self.assertRaises(Conflict) as ctx:
            pins.library_pins(_Handler(), {"action": "pin", "game_id": self.g2, "expected_revision": 0})
        self.assertEqual(ctx.exception.code, "PIN_REVISION_CONFLICT")
        self.assertEqual(ctx.exception.detail["continue_shelf"]["revision"], 1)

        # Fill to 3 pins (g2 with moment m2, g3 game-only)
        res2 = self._pin({"action": "pin", "game_id": self.g2, "moment_id": m2["moment_id"], "expected_revision": 1})
        self.assertEqual(res2["continue_shelf"]["revision"], 2)
        res3 = self._pin({"action": "pin", "game_id": self.g3, "expected_revision": 2})
        self.assertEqual(res3["continue_shelf"]["revision"], 3)

        # 4th pin without replace_game_id -> 409 PINS_FULL
        with self.assertRaises(Conflict) as ctx:
            pins.library_pins(_Handler(), {"action": "pin", "game_id": self.g4, "expected_revision": 3})
        self.assertEqual(ctx.exception.code, "PINS_FULL")

        # 4th pin with unpinned replace_game_id -> 409 PIN_REPLACE_NOT_FOUND
        with self.assertRaises(Conflict) as ctx:
            pins.library_pins(_Handler(), {
                "action": "pin",
                "game_id": self.g4,
                "replace_game_id": "g-not-pinned",
                "expected_revision": 3,
            })
        self.assertEqual(ctx.exception.code, "PIN_REPLACE_NOT_FOUND")

        # 4th pin with valid replace_game_id -> 200 replaces in place
        res4 = self._pin({
            "action": "pin",
            "game_id": self.g4,
            "replace_game_id": self.g1,
            "expected_revision": 3,
        })
        self.assertEqual(res4["continue_shelf"]["revision"], 4)
        self.assertEqual([p["game_id"] for p in res4["continue_shelf"]["pins"]], [self.g4, self.g2, self.g3])

        # Unpin g2 -> preserves moment m2!
        res5 = self._pin({"action": "unpin", "game_id": self.g2, "expected_revision": 4})
        self.assertEqual(res5["continue_shelf"]["revision"], 5)
        self.assertEqual([p["game_id"] for p in res5["continue_shelf"]["pins"]], [self.g4, self.g3])
        saved_g2 = next(g for g in openbox.load_state()["games"] if g["game_id"] == self.g2)
        self.assertTrue(any(m["moment_id"] == m2["moment_id"] for m in saved_g2["moments"]))

    def test_schema7_31_round_trip_preserves_ui_state_and_prunes_dead_refs_on_mutation(self):
        raw = json.loads(self.data_path.read_text(encoding="utf-8"))
        raw["ui_state"]["continue_shelf"] = {
            "revision": 2,
            "unknown_future_flag": "keep-me",
            "pins": [
                {"game_id": "g-deleted"},
                {"game_id": self.g1, "moment_id": "moment-deleted"},
                {"game_id": self.g2},
            ],
        }
        self.data_path.write_text(json.dumps(raw), encoding="utf-8")
        webapp_state.CACHE_EPOCH._invalidate_all()

        # Read sanitizes stale refs without rewriting library.json
        before_bytes = self.data_path.read_bytes()
        pub = _build_public_state()
        self.assertEqual(
            pub["continue_shelf"],
            {
                "revision": 2,
                "pins": [
                    {"game_id": self.g1, "moment_missing": True},
                    {"game_id": self.g2},
                ],
            },
        )
        self.assertEqual(self.data_path.read_bytes(), before_bytes)

        # Next explicit pin mutation prunes dead refs & preserves unrelated ui_state and unknown keys
        self._pin({"action": "pin", "game_id": self.g3, "expected_revision": 2})
        after = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(after["schema_version"], 7)
        self.assertEqual(after["ui_state"]["milestones_seen"], ["first_play"])
        self.assertEqual(after["ui_state"]["custom_31_key"], {"keep": True})
        self.assertEqual(after["ui_state"]["continue_shelf"]["unknown_future_flag"], "keep-me")
        self.assertEqual(
            after["ui_state"]["continue_shelf"]["pins"],
            [{"game_id": self.g1}, {"game_id": self.g2}, {"game_id": self.g3}],
        )

    def test_note_only_moment_and_strict_checkpoint_verification(self):
        game = openbox.load_state()["games"][0]
        state_dir = moments.state_dir_for(game, self.data_path.parent)
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "latest.state").write_bytes(b"state-bytes")
        status = {
            "enabled": True,
            "capable": True,
            "available": True,
            "stale": False,
            "state": {
                "file": "latest.state",
                "capture_id": "cap-launch-1",
                "launch_id": "launch-1",
                "captured_at": "2026-10-01T12:00:00+00:00",
                "adapter_id": "retroarch-snes",
                "emulator_version": "ra-1",
            },
        }

        with patch.object(moments, "resume_status", return_value=status):
            # Explicit capture:false + resume_state:false MUST NOT attach the rolling state
            note_only = self._create_moment(self.g1, trigger="recap", launch_id="launch-1", note="Brass key")
            self.assertIsNone(note_only["resume_state"])
            self.assertEqual(note_only["screenshot"], "")

            # Strict checkpoint with mismatched launch_id -> 409 CHECKPOINT_UNAVAILABLE
            with self.assertRaises(Conflict) as ctx:
                moments.moments_create(_Handler(), {
                    "game_id": self.g1,
                    "trigger": "recap",
                    "launch_id": "launch-2",
                    "note": "Wrong launch",
                    "capture": False,
                    "resume_state": {
                        "capture_id": "cap-launch-1",
                        "launch_id": "launch-2",
                        "strict": True,
                    },
                })
            self.assertEqual(ctx.exception.code, "CHECKPOINT_UNAVAILABLE")

            # Strict checkpoint with exact capture_id + launch_id -> 201 with immutable snapshot
            kept = self._create_moment(
                self.g1,
                trigger="recap",
                launch_id="launch-1",
                note="Boss gate",
                resume_state={
                    "capture_id": "cap-launch-1",
                    "launch_id": "launch-1",
                    "strict": True,
                },
            )
            self.assertIsNotNone(kept["resume_state"])
            self.assertTrue(kept["resume_state"]["immutable"])
            self.assertEqual(kept["resume_state"]["capture_id"], "cap-launch-1")
            self.assertEqual(kept["resume_state"]["launch_id"], "launch-1")

    def test_pinned_moment_protected_from_eviction_and_delete_downgrades_pin_without_deleting_screenshot(self):
        # Create a shared screenshot file inside approved media dir
        shot_dir = self.root / "media" / "moments" / self.g1
        shot_dir.mkdir(parents=True, exist_ok=True)
        shot = shot_dir / "shared.png"
        shot.write_bytes(b"pngdata")

        game = openbox.load_state()["games"][0]
        state_dir = moments.state_dir_for(game, self.data_path.parent)
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "latest.state").write_bytes(b"checkpoint-bytes")
        status = {
            "enabled": True,
            "capable": True,
            "available": True,
            "stale": False,
            "state": {
                "file": "latest.state",
                "capture_id": "cap-pin",
                "launch_id": "launch-pin",
                "captured_at": "2026-10-01T12:00:00+00:00",
                "adapter_id": "retroarch-snes",
                "emulator_version": "ra-1",
            },
        }
        with patch.object(moments, "resume_status", return_value=status):
            pinned = self._create_moment(
                self.g1,
                note="Pinned forever",
                screenshot=str(shot),
                resume_state={"capture_id": "cap-pin", "launch_id": "launch-pin", "strict": True},
            )
        owned_snap = state_dir / pinned["resume_state"]["file"]
        self.assertTrue(owned_snap.is_file())
        self._pin({"action": "pin", "game_id": self.g1, "moment_id": pinned["moment_id"], "expected_revision": 0})

        # Seed 499 extra moments directly, then create 1 more via API (501 -> cap 500)
        state = openbox.load_state()
        extra = [
            {
                "moment_id": f"moment-bulk-{i:04d}",
                "game_id": self.g1,
                "created_at": "2026-10-01T00:00:00+00:00",
                "updated_at": "2026-10-01T00:00:00+00:00",
                "launch_id": "",
                "title": "Moment",
                "note": f"n{i}",
                "trigger": "manual",
                "screenshot": "",
                "resume_state": None,
            }
            for i in range(499)
        ]
        state["games"][0]["moments"].extend(extra)
        openbox.save_state(state)

        self._create_moment(self.g1, note="501st triggers eviction")
        after = openbox.load_state()["games"][0]["moments"]
        self.assertEqual(len(after), moments.MAX_MOMENTS_PER_GAME)
        ids = {m["moment_id"] for m in after}
        self.assertIn(pinned["moment_id"], ids, "pinned Moment must be spared from oldest-first eviction")
        self.assertNotIn("moment-bulk-0000", ids, "oldest unpinned Moment should be evicted")

        # Explicit delete of pinned Moment downgrades pin to game-only, removes owned snapshot, keeps screenshot
        handler = _Handler()
        moments.moments_delete(handler, {"game_id": self.g1, "moment_id": pinned["moment_id"]})
        self.assertEqual(handler.responses[-1][0], 200)
        self.assertTrue(handler.responses[-1][1]["downgraded_pin"])
        self.assertFalse(owned_snap.exists(), "owned moments/ snapshot should be cleaned up on delete")
        self.assertTrue(shot.is_file(), "shared screenshot must NOT be deleted")
        pub = _build_public_state()
        self.assertEqual(pub["continue_shelf"]["pins"], [{"game_id": self.g1}])
        self.assertEqual(pub["continue_shelf"]["revision"], 2)

    def test_second_machine_backup_restore_degrades_gracefully(self):
        # Simulate library restored onto a second machine where snapshot file does not exist
        state = openbox.load_state()
        state["games"][0]["moments"] = [{
            "moment_id": "moment-restored-1",
            "game_id": self.g1,
            "created_at": "2026-10-01T12:00:00+00:00",
            "updated_at": "2026-10-01T12:00:00+00:00",
            "launch_id": "launch-old",
            "title": "Session recap",
            "note": "Use the brass key in the flooded station.",
            "trigger": "recap",
            "screenshot": "",
            "resume_state": {
                "file": "moments/moment-restored-1.state",
                "capture_id": "cap-old",
                "immutable": True,
                "sha256": "deadbeef",
                "adapter_id": "retroarch-snes",
                "emulator_version": "ra-other-machine",
            },
        }]
        state["ui_state"]["continue_shelf"] = {
            "revision": 1,
            "pins": [{"game_id": self.g1, "moment_id": "moment-restored-1"}],
        }
        openbox.save_state(state)

        handler = _Handler()
        moments.moments_list(handler, SimpleNamespace(query="moment_id=moment-restored-1"))
        self.assertEqual(handler.responses[-1][0], 200)
        body = handler.responses[-1][1]
        self.assertEqual(body["item"]["note"], "Use the brass key in the flooded station.")
        self.assertFalse(body["resume_state_available"])

        # Note-only moment resume must cleanly return 404 (not AttributeError!)
        note_only = self._create_moment(self.g1, note="PC reminder")
        with self.assertRaises(NotFound) as ctx:
            with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
                 patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "retroarch-snes"}, "default")):
                moments.moments_resume(_Handler(), {"game_id": self.g1, "moment_id": note_only["moment_id"]})
        self.assertEqual(ctx.exception.code, "MOMENT_RESUME_MISSING")

    def test_pins_edge_cases_and_upgrade_pin_moment_coverage(self):
        # Unauthorized handler returns 403
        unauth = _Handler()
        unauth.authorized = lambda: False
        pins.library_pins(unauth, {"action": "pin", "game_id": self.g1, "expected_revision": 0})
        self.assertEqual(unauth.responses[-1][0], 403)

        # Non-string replace_game_id -> 400
        with self.assertRaises(BadRequest):
            pins.library_pins(_Handler(), {
                "action": "pin",
                "game_id": self.g1,
                "expected_revision": 0,
                "replace_game_id": 999,
            })

        # Malformed raw ui_state.continue_shelf sanitization (bad revision, >3 pins, non-dict, dupes)
        bad_state = {
            "games": openbox.load_state()["games"],
            "ui_state": {
                "continue_shelf": {
                    "revision": True,
                    "pins": [
                        "not-a-dict",
                        {"game_id": 123},
                        {"game_id": ""},
                        {"game_id": self.g1},
                        {"game_id": self.g1},
                        {"game_id": self.g2},
                        {"game_id": self.g3},
                        {"game_id": self.g4},
                    ],
                },
            },
        }
        san = pins.sanitize_continue_shelf(bad_state)
        self.assertEqual(san["revision"], 0)
        self.assertEqual([p["game_id"] for p in san["pins"]], [self.g1, self.g2, self.g3])

        # Helper edge cases for pinned_moment_ids_for_game and downgrade_pins_for_deleted_moment
        self.assertEqual(pins.pinned_moment_ids_for_game(bad_state, ""), set())
        self.assertEqual(
            pins.pinned_moment_ids_for_game(
                {"ui_state": {"continue_shelf": {"pins": ["bad", {"game_id": self.g2, "moment_id": "m2"}]}}},
                self.g1,
            ),
            set(),
        )
        self.assertFalse(pins.downgrade_pins_for_deleted_moment({}, self.g1, ""))
        self.assertFalse(pins.downgrade_pins_for_deleted_moment({"ui_state": {}}, self.g1, "m1"))
        st_downgrade = {"ui_state": {"continue_shelf": {"revision": 1, "pins": ["bad", {"game_id": self.g1, "moment_id": "m1"}]}}}
        self.assertTrue(pins.downgrade_pins_for_deleted_moment(st_downgrade, self.g1, "m1"))

        # Pin g1 game-only when continue_shelf is corrupt, then upgrade g1 to a moment pin
        raw = openbox.load_state()
        raw["ui_state"] = {"continue_shelf": "corrupt"}
        openbox.save_state(raw)
        m1 = self._create_moment(self.g1, note="M1")
        with patch.object(pins, "broadcast_event", side_effect=RuntimeError("sse down")):
            r1 = self._pin({"action": "pin", "game_id": self.g1, "expected_revision": 0})
        self.assertEqual(r1["continue_shelf"]["revision"], 1)

        r2 = self._pin({"action": "pin", "game_id": self.g2, "expected_revision": 1})
        self.assertEqual(r2["continue_shelf"]["revision"], 2)

        # Update already-pinned g1 to point at m1 (in place)
        r3 = self._pin({"action": "pin", "game_id": self.g1, "moment_id": m1["moment_id"], "expected_revision": 2})
        self.assertEqual(r3["continue_shelf"]["pins"][0], {"game_id": self.g1, "moment_id": m1["moment_id"]})

        # Update already-pinned g1 with invalid replace_game_id -> 409
        with self.assertRaises(Conflict) as ctx:
            pins.library_pins(_Handler(), {
                "action": "pin",
                "game_id": self.g1,
                "moment_id": None,
                "replace_game_id": self.g4,
                "expected_revision": 3,
            })
        self.assertEqual(ctx.exception.code, "PIN_REPLACE_NOT_FOUND")

        # Update already-pinned g1 while explicitly replacing g2
        r4 = self._pin({
            "action": "pin",
            "game_id": self.g1,
            "moment_id": None,
            "replace_game_id": self.g2,
            "expected_revision": 3,
        })
        self.assertEqual(r4["continue_shelf"]["pins"], [{"game_id": self.g1}])

        # Concurrent no-op inside transact_state raises _PinNoOp and returns 200 without broadcast
        real_eval = pins._evaluate_pin_mutation
        calls = {"n": 0}

        def fake_eval(st, req):
            calls["n"] += 1
            if calls["n"] == 1:
                return True, 5, [{"game_id": self.g1}], {"revision": 5, "pins": [{"game_id": self.g1}]}
            return False, 4, [{"game_id": self.g1}], {"revision": 4, "pins": [{"game_id": self.g1}]}

        with patch.object(pins, "_evaluate_pin_mutation", side_effect=fake_eval), \
             patch.object(pins, "broadcast_event") as mock_sse:
            res = self._pin({"action": "pin", "game_id": self.g1, "expected_revision": 4})
            self.assertEqual(res["continue_shelf"]["revision"], 4)
            mock_sse.assert_not_called()
        self.assertIsNotNone(real_eval)

    def test_moment_resume_availability_and_snapshot_cleanup_branches(self):
        state = openbox.load_state()
        game = state["games"][0]
        state_dir = moments.state_dir_for(game, self.data_path.parent)
        snap_dir = state_dir / "moments"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap = snap_dir / "m-live.state"
        snap.write_bytes(b"abc")

        # Note-only & non-immutable & invalid relative path
        self.assertEqual(moments._evaluate_moment_resume_availability(state, game, {"resume_state": None}), (False, "none"))
        self.assertEqual(moments._evaluate_moment_resume_availability(state, game, {"resume_state": {"immutable": False}}), (False, "missing-snapshot"))
        self.assertEqual(moments._evaluate_moment_resume_availability(state, game, {"resume_state": {"immutable": True, "file": "../escape.state"}}), (False, "invalid-snapshot"))

        valid_m = {
            "resume_state": {
                "immutable": True,
                "file": "moments/m-live.state",
                "adapter_id": "retroarch-snes",
                "emulator_version": "fp-1",
            },
        }
        with patch.object(moments, "resume_status", return_value={"enabled": False, "capable": True}):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "disabled"))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": False}):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "unsupported"))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
             patch.object(moments, "adapter_for_launch", return_value=(None, "default")):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "unsupported"))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
             patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "other"}, "default")):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "adapter-changed"))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
             patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "retroarch-snes"}, "default")), \
             patch.object(moments, "emulator_fingerprint", return_value="fp-2"):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "emulator-changed"))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
             patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "retroarch-snes"}, "default")), \
             patch.object(moments, "emulator_fingerprint", return_value="fp-1"):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (True, "ok"))

        # Cleanup skips when another moment still references the file, ignores non-dicts/symlinks/errors
        moments._cleanup_owned_snapshot_file(game, valid_m, ["bad-item", valid_m])
        self.assertTrue(snap.is_file())
        moments._cleanup_owned_snapshot_file(game, {"resume_state": None}, [])
        moments._cleanup_owned_snapshot_file(game, {"resume_state": {"immutable": True, "file": "other/x.state"}}, [])
        sym = snap_dir / "sym.state"
        sym.symlink_to(snap)
        sym_m = {"resume_state": {"immutable": True, "file": "moments/sym.state", "adapter_id": "retroarch-snes", "emulator_version": "fp-1"}}
        moments._cleanup_owned_snapshot_file(game, sym_m, [])
        self.assertTrue(sym.is_symlink())
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
             patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "retroarch-snes"}, "default")), \
             patch.object(moments, "emulator_fingerprint", return_value="fp-1"):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, sym_m), (False, "missing-snapshot"))
        sym.unlink()
        with patch.object(moments, "state_dir_for", side_effect=OSError("disk error")):
            moments._cleanup_owned_snapshot_file(game, valid_m, [])
            with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True}), \
                 patch.object(moments, "adapter_for_launch", return_value=({"adapter_id": "retroarch-snes"}, "default")), \
                 patch.object(moments, "emulator_fingerprint", return_value="fp-1"):
                self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "missing-snapshot"))
        with patch.object(moments, "resume_status", side_effect=RuntimeError("probe boom")):
            self.assertEqual(moments._evaluate_moment_resume_availability(state, game, valid_m), (False, "unsupported"))
        moments._cleanup_owned_snapshot_file(game, valid_m, [])
        self.assertFalse(snap.exists())

        # Strict _resume_link rejects missing capture_id, missing launch_id, non-dict requested, and False with require_checkpoint
        with self.assertRaises(Conflict):
            moments._resume_link(game, state, False, require_checkpoint=True)
        with patch.object(moments, "resume_status", side_effect=RuntimeError("probe fail")):
            self.assertIsNone(moments._resume_link(game, state, {}))
        with patch.object(moments, "resume_status", return_value={"enabled": True, "capable": True, "available": True, "stale": False, "state": None}):
            self.assertIsNone(moments._resume_link(game, state, {}))
        with patch.object(moments, "resume_status", return_value={
            "enabled": True, "capable": True, "available": True, "stale": False,
            "state": {"file": "a.state", "capture_id": "c1", "launch_id": "l1"},
        }):
            with self.assertRaises(Conflict):
                moments._resume_link(game, state, {"strict": True})
            with self.assertRaises(Conflict):
                moments._resume_link(game, state, {"capture_id": "c1", "strict": True})
            with self.assertRaises(Conflict):
                moments._resume_link(game, state, {"file": "other.state", "capture_id": "c1", "launch_id": "l1", "strict": True})
            with self.assertRaises(Conflict):
                moments._resume_link(game, state, True, require_checkpoint=True)
            # Non-existent source state file in strict mode -> 409
            with self.assertRaises(Conflict):
                moments._resume_link(game, state, {"capture_id": "c1", "launch_id": "l1", "strict": True})
            # Symlink source file -> rejected
            bad_src = state_dir / "a.state"
            bad_src.symlink_to(self.root / "game1.sfc")
            self.assertIsNone(moments._resume_link(game, state, {"capture_id": "c1", "launch_id": "l1"}))
            bad_src.unlink()
            # Copy error -> fails cleanly
            real_src = state_dir / "a.state"
            real_src.write_bytes(b"ok")
            with patch.object(moments.shutil, "copyfile", side_effect=OSError("disk full")):
                self.assertIsNone(moments._resume_link(game, state, {"capture_id": "c1", "launch_id": "l1"}))
            real_src.unlink()

        # moments_delete SSE broadcast failure still returns 200 with downgraded_pin=True
        m_del = self._create_moment(self.g1, note="Delete with broken SSE")
        self._pin({"action": "pin", "game_id": self.g1, "moment_id": m_del["moment_id"], "expected_revision": 0})
        handler = _Handler()
        with patch.object(moments, "broadcast_event", side_effect=RuntimeError("sse broken")):
            moments.moments_delete(handler, {"game_id": self.g1, "moment_id": m_del["moment_id"]})
        self.assertEqual(handler.responses[-1][0], 200)
        self.assertTrue(handler.responses[-1][1]["downgraded_pin"])

    def test_hidden_games_cannot_be_pinned_and_are_omitted_on_read(self):
        self._pin({"action": "pin", "game_id": self.g1, "expected_revision": 0})
        raw = openbox.load_state()
        raw["games"][0]["hidden"] = True
        raw["games"][1]["hidden"] = True
        openbox.save_state(raw)
        webapp_state.CACHE_EPOCH._invalidate_all()

        # Read omits hidden pinned game without rewriting disk
        before_bytes = self.data_path.read_bytes()
        pub = _build_public_state()
        self.assertEqual(pub["continue_shelf"], {"revision": 1, "pins": []})
        self.assertEqual(self.data_path.read_bytes(), before_bytes)

        # Pinning a hidden game returns 400 GAME_HIDDEN
        with self.assertRaises(BadRequest) as ctx:
            pins.library_pins(_Handler(), {"action": "pin", "game_id": self.g2, "expected_revision": 1})
        self.assertEqual(ctx.exception.code, "GAME_HIDDEN")


if __name__ == "__main__":
    unittest.main()
