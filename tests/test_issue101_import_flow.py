#!/usr/bin/env python3
"""Comprehensive tests for GitHub Issue #101 import pipeline, relinking, reset/redo, and progress."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


def _make_import_handler():
    from handlers.imports import ImportsHandlers

    class MockHandler(ImportsHandlers):
        def __init__(self):
            self.sent = None
            self.headers = {}

        def send_json(self, code, body):
            self.sent = (code, body)

    return MockHandler()


def _make_library_handler():
    from handlers.library import LibraryHandlers

    class MockHandler(LibraryHandlers):
        def __init__(self):
            self.sent = None
            self.headers = {}

        def send_json(self, code, body):
            self.sent = (code, body)

    return MockHandler()


class Issue101SettingsAndOperationsTest(unittest.TestCase):
    def test_known_settings_and_relink_mode_normalization(self):
        from settings_schema import (
            DEFAULT_INSPECT_ARCHIVES_ON_IMPORT,
            DEFAULT_RELINK_MOVED_ON_IMPORT,
            KNOWN_SETTINGS,
            normalize_relink_mode,
        )

        self.assertIn("inspect_archives_on_import", KNOWN_SETTINGS)
        self.assertIn("relink_moved_on_import", KNOWN_SETTINGS)
        self.assertTrue(DEFAULT_INSPECT_ARCHIVES_ON_IMPORT)
        self.assertEqual(DEFAULT_RELINK_MOVED_ON_IMPORT, "auto")
        self.assertEqual(normalize_relink_mode("auto"), "auto")
        self.assertEqual(normalize_relink_mode(" ASK "), "ask")
        self.assertEqual(normalize_relink_mode("Off"), "off")
        self.assertEqual(normalize_relink_mode("invalid"), "auto")
        self.assertEqual(normalize_relink_mode(None), "auto")
        self.assertEqual(normalize_relink_mode(123), "auto")

    def test_operations_import_scan_policy_and_sse_keys(self):
        from pkg.state.operations import (
            OPERATION_POLICIES,
            SSE_EVENT_PROGRESS,
            SSE_PAYLOAD_KEYS,
        )

        self.assertIn("import.scan", OPERATION_POLICIES)
        keys = SSE_PAYLOAD_KEYS[SSE_EVENT_PROGRESS]
        for expected in (
            "job_id",
            "type",
            "state",
            "phase",
            "current",
            "total",
            "message",
            "source_path",
            "current_path",
            "current_title",
            "added",
            "relinked",
            "skipped",
            "ambiguous",
            "errors",
        ):
            self.assertIn(expected, keys)


class Issue101RelinkAndImportFlowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_file = self.tmp / "data" / "library.json"
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        self.state = {
            "games": [],
            "playlists": [],
            "settings": {},
        }
        self._store_patches = [
            mock.patch("pkg.state.imports.DATA", self.data_file),
            mock.patch("pkg.state.imports.load_state", side_effect=lambda: self.state),
            mock.patch("pkg.state.imports.update_state", side_effect=self._apply_mutate),
            mock.patch("pkg.state.imports.enqueue_import_media"),
            mock.patch("pkg.state.imports.emit_plugin_event"),
            mock.patch("handlers.imports.load_state_view", side_effect=lambda: self.state),
            mock.patch("handlers.imports.load_state", side_effect=lambda: self.state),
            mock.patch("handlers.imports.broadcast_event"),
            mock.patch("handlers.imports.clear_file_probe_cache"),
            mock.patch("webapp_state.transact_state", side_effect=self._apply_transact),
        ]
        for p in self._store_patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._store_patches):
            p.stop()
        self._tmp.cleanup()

    def _apply_mutate(self, mutate):
        mutate(self.state)
        return self.state

    def _apply_transact(self, mutate):
        ret = mutate(self.state)
        return self.state, ret

    def test_auto_relink_preserves_metadata_and_upgrades_generic_platform(self):
        from pkg.state.imports import import_folder_path_detailed

        new_dir = self.tmp / "moved"
        new_dir.mkdir()
        rom = new_dir / "Chrono Trigger.sfc"
        rom.write_bytes(b"snes-rom")

        self.state["games"] = [{
            "game_id": "g-chrono",
            "id": 7,
            "name": "Chrono Trigger (Custom)",
            "platform": "Disc image",
            "path": str(self.tmp / "old" / "Chrono Trigger.sfc"),
            "playtime_seconds": 3600,
            "favorite": True,
            "notes": [{"ts": "2026-01-01", "text": "Great RPG"}],
            "cover": "/media/chrono.png",
        }]
        res = import_folder_path_detailed(new_dir, relink_mode="auto")
        self.assertEqual(res["added"], 0)
        self.assertEqual(res["relinked"], 1)
        self.assertEqual(len(res["relinked_items"]), 1)
        self.assertEqual(len(self.state["games"]), 1)
        g = self.state["games"][0]
        self.assertEqual(g["path"], str(rom))
        self.assertEqual(g["game_id"], "g-chrono")
        self.assertEqual(g["name"], "Chrono Trigger (Custom)")
        self.assertEqual(g["playtime_seconds"], 3600)
        self.assertTrue(g["favorite"])
        self.assertEqual(g["cover"], "/media/chrono.png")
        self.assertNotEqual(g["platform"], "Disc image")

    def test_ask_mode_queues_pending_without_mutating_or_duplicating(self):
        from pkg.state.imports import import_folder_path_detailed

        new_dir = self.tmp / "moved_ask"
        new_dir.mkdir()
        rom = new_dir / "Metroid.sfc"
        rom.write_bytes(b"rom")
        old_path = str(self.tmp / "missing" / "Metroid.sfc")
        self.state["games"] = [{
            "game_id": "g-metroid",
            "name": "Super Metroid",
            "platform": "SNES",
            "path": old_path,
        }]
        res = import_folder_path_detailed(new_dir, relink_mode="ask")
        self.assertEqual(res["added"], 0)
        self.assertEqual(res["relinked"], 0)
        self.assertEqual(len(res["pending_relinks"]), 1)
        self.assertEqual(res["pending_relinks"][0]["game_id"], "g-metroid")
        self.assertEqual(len(self.state["games"]), 1)
        self.assertEqual(self.state["games"][0]["path"], old_path)

    def test_off_mode_appends_new_entry(self):
        from pkg.state.imports import import_folder_path_detailed

        new_dir = self.tmp / "moved_off"
        new_dir.mkdir()
        (new_dir / "Earthbound.sfc").write_bytes(b"rom")
        self.state["games"] = [{
            "game_id": "g-eb",
            "name": "EarthBound",
            "platform": "SNES",
            "path": str(self.tmp / "missing" / "Earthbound.sfc"),
        }]
        res = import_folder_path_detailed(new_dir, relink_mode="off")
        self.assertEqual(res["relinked"], 0)
        self.assertEqual(res["added"], 1)
        self.assertEqual(len(self.state["games"]), 2)

    def test_ambiguous_relink_and_url_skip_and_manual_relink_endpoint(self):
        from pkg.state.imports import (
            get_import_progress,
            import_folder_path_detailed,
            set_import_progress,
        )

        new_dir = self.tmp / "amb"
        new_dir.mkdir()
        rom = new_dir / "Doom.iso"
        rom.write_bytes(b"iso")
        self.state["games"] = [
            {"game_id": "g1", "name": "Doom A", "platform": "PC", "path": str(self.tmp / "a" / "Doom.iso")},
            {"game_id": "g2", "name": "Doom B", "platform": "PC", "path": str(self.tmp / "b" / "Doom.iso")},
            {"game_id": "g-steam", "name": "Steam Doom", "platform": "PC", "path": "steam://rungameid/2280"},
        ]
        res = import_folder_path_detailed(new_dir, relink_mode="auto")
        self.assertEqual(res["added"], 0)
        self.assertEqual(res["relinked"], 0)
        self.assertEqual(len(res["ambiguous_relinks"]), 1)
        self.assertEqual(len(res["ambiguous_relinks"][0]["matches"]), 2)
        self.assertEqual(len(self.state["games"]), 3)

        # Manual relink resolves ambiguity and clears it from progress snapshot.
        set_import_progress({
            "active": False,
            "job_id": "j1",
            "mode": "folder",
            "state": "succeeded",
            "phase": "done",
            "pending_relinks": [],
            "ambiguous_relinks": res["ambiguous_relinks"],
        })
        handler = _make_import_handler()
        handler._api_post_api_v2_import_relink({
            "selections": [
                {"game_id": "g1", "new_path": str(rom)},
                {"game_id": "g2", "new_path": str(rom)},  # already owned by g1
                {"game_id": "g-steam", "new_path": str(self.tmp / "nope.iso")},
            ]
        })
        code, body = handler.sent
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["relinked"], 1)
        self.assertEqual(body["skipped"], 2)
        self.assertEqual(self.state["games"][0]["path"], str(rom))
        self.assertEqual(get_import_progress()["ambiguous_relinks"], [])

    def test_collect_import_sources_unions_watch_and_emulator_scan_configs(self):
        from pkg.state.imports import collect_import_sources

        d1 = self.tmp / "roms1"
        d2 = self.tmp / "roms2"
        d1.mkdir()
        d2.mkdir()
        state = {
            "settings": {
                "watch_folders": [str(d1), str(self.tmp / "missing")],
                "emulator_scan_configs": [
                    {"folder": str(d1)},  # duplicate
                    {"folder": str(d2)},
                    {"folder": str(self.tmp / "missing2")},
                ],
            }
        }
        sources = collect_import_sources(state)
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources, [str(d1), str(d2)])

    def test_async_import_run_and_progress_and_library_reset(self):
        from app.job_manager import JobManager
        from api_errors import BadRequest
        from pkg.state.imports import get_import_progress
        from pkg.state.operations import get_operation_service, reset_operation_service_for_tests

        reset_operation_service_for_tests()
        op_svc = get_operation_service(self.data_file)
        jm = JobManager(max_workers=2)

        rom_dir = self.tmp / "watch_roms"
        rom_dir.mkdir()
        rom = rom_dir / "F-Zero.sfc"
        rom.write_bytes(b"snes")

        media_dir = self.data_file.parent / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        cached_cover = media_dir / "cover.png"
        cached_cover.write_bytes(b"png")
        outside = self.tmp / "outside.txt"
        outside.write_text("keep")
        symlink_escape = media_dir / "escape.txt"
        try:
            os.symlink(outside, symlink_escape)
        except OSError:
            symlink_escape = None

        self.state["settings"] = {
            "watch_folders": [str(rom_dir)],
            "emulator_scan_configs": [],
            "storefront_auto_import": {"steam": {"enabled": True}},
        }
        self.state["games"] = [
            {"game_id": "g-old", "name": "Old Game", "platform": "SNES", "path": str(self.tmp / "old.sfc")}
        ]
        self.state["playlists"] = [
            {"name": "Favs", "type": "manual", "members": ["g-old"]},
        ]

        imp_handler = _make_import_handler()
        lib_handler = _make_library_handler()
        with (
            mock.patch("handlers.imports.JOB_MANAGER", jm),
            mock.patch("openbox.DATA", self.data_file),
            mock.patch("handlers.library.load_state", side_effect=lambda: self.state),
            mock.patch("handlers.library.transact_state", side_effect=self._apply_transact),
            mock.patch("handlers.library.clear_file_probe_cache"),
            mock.patch("handlers.library.bump_media_epoch"),
            mock.patch("pkg.state.operations._SERVICE", op_svc),
        ):
            # Missing / non-bool confirm must fail 400
            with self.assertRaises(BadRequest):
                lib_handler._api_post_api_v2_library_reset({"confirm": "true"})
            with self.assertRaises(BadRequest):
                lib_handler._api_post_api_v2_library_reset({})

            # Reset with backup + delete_media + redo_imports
            lib_handler._api_post_api_v2_library_reset({
                "confirm": True,
                "create_backup": True,
                "delete_media": True,
                "redo_imports": True,
            })
            code, body = lib_handler.sent
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["removed"], 1)
            self.assertTrue(body["backup_path"])
            self.assertTrue(Path(body["backup_path"]).is_file())
            self.assertTrue(body["redo_started"])
            self.assertTrue(body["job_id"])
            self.assertEqual(body["sources_queued"], [str(rom_dir)])
            self.assertEqual(self.state["playlists"][0]["members"], [])
            self.assertEqual(self.state["settings"]["watch_folders"], [str(rom_dir)])
            self.assertEqual(self.state["settings"]["storefront_auto_import"], {"steam": {"enabled": True}})
            self.assertFalse(cached_cover.exists())
            self.assertTrue(outside.exists())

            # Wait briefly for async redo job to finish
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                prog = get_import_progress()
                if not prog["active"] and prog["state"] in ("succeeded", "failed", "cancelled"):
                    break
                time.sleep(0.02)
            prog = get_import_progress()
            self.assertEqual(prog["state"], "succeeded")
            self.assertEqual(prog["added"], 1)
            self.assertEqual(self.state["games"][0]["path"], str(rom))

            # Async POST /api/v2/import/run with folder mode
            imp_handler._api_post_api_v2_import_run({"mode": "folder", "folder": str(rom_dir)})
            code, body = imp_handler.sent
            self.assertEqual(code, 202)
            self.assertTrue(body["ok"])
            self.assertEqual(body["status"], "queued")
            self.assertEqual(body["mode"], "folder")
            self.assertEqual(body["sources"], [str(rom_dir)])
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                prog = get_import_progress()
                if not prog["active"] and prog["state"] == "succeeded":
                    break
                time.sleep(0.02)
            imp_handler._api_get_api_v2_import_progress(None)
            pcode, pbody = imp_handler.sent
            self.assertEqual(pcode, 200)
            self.assertEqual(pbody["skipped"], 1)
            self.assertEqual(pbody["added"], 0)
        jm.shutdown(wait=True, cancel_futures=False)
        reset_operation_service_for_tests()


if __name__ == "__main__":
    unittest.main()
