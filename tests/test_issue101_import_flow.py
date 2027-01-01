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

    def test_relink_validation_progress_cleanup_and_source_collection(self):
        from pkg.state.imports import (
            apply_relink_selections,
            collect_import_sources,
            get_import_progress,
            import_folder_path,
            remove_resolved_relinks_from_progress,
            set_import_progress,
        )

        # collect_import_sources edge cases + dedupe
        self.assertEqual(collect_import_sources("bad"), [])
        d1 = self.tmp / "roms1"
        d2 = self.tmp / "roms2"
        d1.mkdir()
        d2.mkdir()
        sources = collect_import_sources({
            "settings": {
                "watch_folders": ["", str(self.tmp / "missing"), str(d1)],
                "emulator_scan_configs": ["not-a-dict", {"folder": str(d1)}, {"folder": str(d2)}],
            }
        })
        self.assertEqual(sources, [str(d1), str(d2)])

        # remove_resolved_relinks_from_progress edge cases & removals
        remove_resolved_relinks_from_progress(set(), set(), data_dir=self.data_file.parent)
        remove_resolved_relinks_from_progress({"g1"}, set(), data_dir=self.tmp / "never_set")
        set_import_progress({
            "pending_relinks": [{"game_id": "g1", "new_path": "/a"}, {"game_id": "g2", "new_path": "/b"}],
            "ambiguous_relinks": [
                {"new_path": "/drop", "matches": [{"game_id": "g9"}]},
                {"new_path": "/drop2", "matches": ["bad", {"game_id": "g1"}]},
                {"new_path": "/keep", "matches": [{"game_id": "g3"}]},
            ],
        }, data_dir=self.data_file.parent)
        remove_resolved_relinks_from_progress({"g1"}, {"/drop"}, data_dir=self.data_file.parent)
        snap = get_import_progress(data_dir=self.data_file.parent)
        self.assertEqual([i["game_id"] for i in snap["pending_relinks"]], ["g2"])
        self.assertEqual([i["new_path"] for i in snap["ambiguous_relinks"]], ["/keep"])

        # apply_relink_selections validation + platform upgrade
        owned = d1 / "owned.sfc"
        moved = d1 / "moved.iso"
        owned.write_bytes(b"1")
        moved.write_bytes(b"2")
        self.state["games"] = [
            {"game_id": "g-owner", "name": "Owner", "platform": "SNES", "path": str(owned)},
            {"game_id": "g-disc", "name": "Disc", "platform": "Disc image", "path": str(self.tmp / "old.iso")},
        ]
        res = apply_relink_selections([
            "not-a-dict",
            {"game_id": "", "new_path": str(moved)},
            {"game_id": "g-disc", "new_path": str(self.tmp / "nope.iso")},
            {"game_id": "g-missing", "new_path": str(moved)},
            {"game_id": "g-disc", "new_path": str(owned)},
            {"game_id": "g-disc", "new_path": str(moved), "platform": "PSP"},
        ])
        self.assertEqual(res["relinked"], 1)
        self.assertEqual(res["skipped"], 5)
        self.assertEqual(res["results"][0]["reason"], "invalid_selection")
        self.assertEqual(res["results"][1]["reason"], "invalid_selection")
        self.assertEqual(res["results"][2]["reason"], "missing_target")
        self.assertEqual(res["results"][3]["reason"], "game_not_found")
        self.assertEqual(res["results"][4]["reason"], "path_already_owned")
        self.assertEqual(self.state["games"][1]["platform"], "PSP")

        # import_folder_path progress callback resilience + inspect_archives=None + generic incompatibility
        self.state["settings"]["inspect_archives_on_import"] = None
        (d2 / "game.iso").write_bytes(b"")
        self.state["games"].append({"game_id": "g-gen", "name": "Gen", "platform": "SNES", "path": str(self.tmp / "x/game.iso")})
        events = []

        def flaky_cb(ev):
            events.append(ev)
            if len(events) == 1:
                raise RuntimeError("boom")

        def fake_scan(folder, exts, pmap, progress_callback=None, inspect_archives=True):
            self.assertTrue(inspect_archives)
            if progress_callback:
                progress_callback(processed_count=1, found_count=2, current_path="a", current_title="A")
            return [
                {"name": "Game", "platform": "PSP", "path": str(d2 / "game.iso"), "archive_member": "g.iso", "extract_archive": True},
                {"name": "SkipMe", "platform": "SNES", "path": str(owned)},
            ]

        with mock.patch("pkg.state.imports.import_multi_platform", side_effect=fake_scan):
            added, _found, recs = import_folder_path(d2, recommend=True, relink_mode="auto", inspect_archives=None, progress_cb=flaky_cb)
        self.assertEqual(added, 1)
        self.assertIsInstance(recs, dict)
        self.assertTrue(any(ev.get("current") == 1 and ev.get("total") == 2 for ev in events))

        # Generic missing file with compatible platform still upgrades Disc image & copies archive_member
        self.state["games"] = [
            {"game_id": "g-compat", "name": "Compat", "platform": "Disc image", "path": str(self.tmp / "old/disc.iso")},
        ]
        with mock.patch(
            "pkg.state.imports.import_multi_platform",
            return_value=[{"name": "Compat", "platform": "PlayStation", "path": str(d2 / "disc.iso"), "archive_member": "disc.iso", "extract_archive": True}],
        ):
            _ = import_folder_path(d2, recommend=False, relink_mode="auto", return_details=False)
        self.assertEqual(self.state["games"][0]["platform"], "PlayStation")
        self.assertEqual(self.state["games"][0]["archive_member"], "disc.iso")

    def test_handlers_imports_watch_errors_cancel_and_setup_progress(self):
        from api_errors import BadRequest
        from handlers.imports import queue_import_job
        from handlers.library import _remove_all_cached_media
        from handlers.setup import SetupHandlers
        from job_manager import JobManager
        from pkg.state.imports import get_import_progress
        from pkg.state.operations import reset_operation_service_for_tests

        imp = _make_import_handler()
        with self.assertRaises(BadRequest):
            queue_import_job("bogus")
        with self.assertRaises(BadRequest):
            queue_import_job("folder", folder="")
        with self.assertRaises(BadRequest):
            queue_import_job("folder", folder=str(self.tmp / "missing_dir"))
        with self.assertRaises(BadRequest):
            imp._api_post_api_v2_import_relink({"selections": "not-a-list"})

        # Sync watch scan with one valid folder + one failing folder
        rom_dir = self.tmp / "watch_sync"
        rom_dir.mkdir()
        (rom_dir / "Kirby.sfc").write_bytes(b"SFC")
        self.state["settings"]["watch_folders"] = [str(rom_dir), str(self.tmp / "gone_watch")]
        imp.scan_watch_folders({"relink_mode": "auto"})
        code, body = imp.sent
        self.assertEqual(code, 200)
        self.assertEqual(body["added"], 1)
        self.assertEqual(len(body["errors"]), 1)

        # POST /api/v2/import/run with non-bool inspect_archives + failing watch source
        jm = JobManager(max_workers=1)
        reset_operation_service_for_tests()
        with mock.patch("handlers.imports.JOB_MANAGER", jm), mock.patch("handlers.setup.JOB_MANAGER", jm):
            self.state["settings"]["watch_folders"] = [str(rom_dir)]
            with mock.patch("handlers.imports.import_folder_path_detailed", side_effect=ValueError("scan failed")):
                imp._api_post_api_v2_import_run({"mode": "watch", "inspect_archives": "yes"})
                self.assertEqual(imp.sent[0], 202)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    prog = get_import_progress(data_dir=self.data_file.parent)
                    if not prog["active"] and prog["state"] == "failed":
                        break
                    time.sleep(0.02)
                self.assertEqual(get_import_progress(data_dir=self.data_file.parent)["state"], "failed")

            # Cancelled watch job before first folder
            class _CancelledCtx:
                job_id = "cancel-1"

                def is_set(self):
                    return True

                def progress(self, **_kw):
                    pass

            captured = {}

            def fake_submit(name, worker, **_kw):
                captured["res"] = worker(_CancelledCtx())
                return {"job_id": "cancel-1", "state": "cancelled"}

            with mock.patch.object(jm, "submit", side_effect=fake_submit):
                queue_import_job("watch")
            self.assertTrue(captured["res"]["cancelled"])

            # POST /api/v2/import failing folder triggers failed progress snapshot
            with self.assertRaises(ValueError):
                imp._api_post_api_import({"folder": str(self.tmp / "nope"), "inspect_archives": False})
            self.assertEqual(get_import_progress(data_dir=self.data_file.parent)["state"], "failed")

            # SetupHandlers preview & commit progress reporting
            class MockSetup(SetupHandlers):
                def __init__(self):
                    self.sent = None

                def send_json(self, code, body):
                    self.sent = (code, body)

            setup = MockSetup()
            fake_preview = {"preview_id": "pv1", "revision": 1, "expires_at": "2099-01-01", "state": "queued"}
            with (
                mock.patch("handlers.setup.create_preview_record", return_value=fake_preview),
                mock.patch("handlers.setup.save_preview"),
                mock.patch("handlers.setup.run_scan_job", return_value={"ok": True}),
                mock.patch("handlers.setup.attach_preview_job_id", return_value=fake_preview),
                mock.patch("handlers.setup.load_preview", return_value=fake_preview),
                mock.patch("handlers.setup.commit_preview", return_value={"committed": True}),
                mock.patch("handlers.setup._preview_state_for_job", return_value="queued"),
            ):
                setup._api_post_api_v2_setup_preview({"sources": [{"path": str(rom_dir)}]})
                self.assertEqual(setup.sent[0], 202)
                setup._api_post_api_v2_setup_commit({"preview_id": "pv1", "revision": 1, "emulator_choices": []})
                self.assertEqual(setup.sent[0], 202)
                jm.shutdown(wait=True, cancel_futures=False)
        reset_operation_service_for_tests()

        # _remove_all_cached_media edge cases (missing root, symlink root, nested dir + symlink child)
        self.assertEqual(_remove_all_cached_media(self.tmp / "no_media"), 0)
        real_media = self.tmp / "real_media"
        nested = real_media / "sub"
        nested.mkdir(parents=True)
        (nested / "img.png").write_bytes(b"png")
        outside = self.tmp / "outside_file.png"
        outside.write_bytes(b"keep")
        (nested / "link.png").symlink_to(outside)
        sym_root = self.tmp / "sym_media"
        sym_root.symlink_to(real_media)
        self.assertEqual(_remove_all_cached_media(sym_root), 0)
        self.assertEqual(_remove_all_cached_media(real_media), 1)
        self.assertTrue(outside.exists())

    def test_archive_lister_preview_files_and_import_progress_helpers(self):
        import zipfile

        import archives
        from pkg.parity import parity_import, parity_setup_preview

        # find_archive_lister branches
        with mock.patch("archives.shutil.which", side_effect=lambda n: "/usr/bin/7z" if n == "7z" else None):
            self.assertEqual(archives.find_archive_lister(), ("7z", "/usr/bin/7z"))
        with mock.patch("archives.shutil.which", side_effect=lambda n: "/usr/bin/bsdtar" if n == "bsdtar" else None):
            self.assertEqual(archives.find_archive_lister(), ("bsdtar", "/usr/bin/bsdtar"))
        with mock.patch("archives.shutil.which", return_value=None):
            self.assertIsNone(archives.find_archive_lister())

        # _read_bsdtar_listing error & oversize branches
        fake_fail = mock.Mock(returncode=1, stdout=b"")
        with mock.patch("archives.subprocess.run", return_value=fake_fail):
            with self.assertRaises(ValueError):
                archives._read_bsdtar_listing("bsdtar", "x.rar")
        fake_big = mock.Mock(returncode=0, stdout=b"a" * (archives.MAX_ARCHIVE_LISTING_BYTES + 1))
        with mock.patch("archives.subprocess.run", return_value=fake_big):
            with self.assertRaises(ValueError):
                archives._read_bsdtar_listing("bsdtar", "x.rar")

        # parity_import helpers: _emit_progress swallow + detect_import_platform error/unknown member
        parity_import._emit_progress(lambda **_kw: (_ for _ in ()).throw(RuntimeError("x")), phase="scan")
        iso = self.tmp / "weird.iso"
        iso.write_bytes(b"")
        with mock.patch("pkg.parity.parity_rom_detect.detect_rom_platform", side_effect=OSError("bad")):
            self.assertEqual(parity_import.detect_import_platform(iso, {".iso": "Disc image"}, "Disc image"), ("Disc image", {}))
        with mock.patch(
            "pkg.parity.parity_rom_detect.detect_rom_platform",
            return_value={"platform": "", "archive_member": "inner.gba", "extract_archive": True},
        ):
            plat, fields = parity_import.detect_import_platform(
                self.tmp / "pack.zip", {".gba": "Game Boy Advance"}, "Archive"
            )
            self.assertEqual(plat, "Game Boy Advance")
            self.assertEqual(fields, {"archive_member": "inner.gba", "extract_archive": True})

        # parity_setup_preview._scan_files_source with zipped GBA ROM
        zpath = self.tmp / "bundle.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("Legend.gba", b"GBA")
        games, _fp = parity_setup_preview._scan_files_source({"id": "f1", "paths": [str(zpath)]})
        self.assertEqual(games[0]["platform"], "Game Boy Advance")
        self.assertEqual(games[0]["archive_member"], "Legend.gba")
        self.assertTrue(games[0]["extract_archive"])

        # parity_setup_preview._scan_files_source branch when detector returns empty platform + member
        with mock.patch(
            "pkg.parity.parity_rom_detect.detect_rom_platform",
            return_value={"platform": "", "archive_member": "Inner.gba", "extract_archive": True},
        ):
            g2, _ = parity_setup_preview._scan_files_source({"id": "f2", "paths": [str(zpath)]})
            self.assertEqual(g2[0]["platform"], "Game Boy Advance")

    def test_extra_edge_coverage_for_issue101_gate(self):
        import zipfile

        from handlers.imports import queue_import_job
        from handlers.setup import SetupHandlers
        from pkg.parity import parity_import, parity_rom_detect
        from pkg.state import imports as state_imports

        # pkg/state/imports.py helper edge cases
        fresh_dir = self.tmp / "fresh_progress"
        state_imports.update_import_progress({"added": 1}, data_dir=fresh_dir)
        self.assertEqual(state_imports.get_import_progress(data_dir=fresh_dir)["added"], 1)
        self.assertEqual(state_imports._normalize_local_path(""), "")
        self.assertEqual(
            state_imports._normalize_local_path("/tmp/foo/bar/"),
            os.path.normpath("/tmp/foo/bar"),
        )
        self.assertEqual(state_imports._game_id_str({"id": 5}), "5")
        self.assertEqual(state_imports._game_public_id({}), "")
        self.assertEqual(state_imports.collect_import_sources({"settings": "bad"}), [])
        self.state["games"] = "not-a-list"
        self.assertEqual(state_imports.apply_relink_selections([{"game_id": "g", "new_path": "p"}])["relinked"], 0)
        self.state["games"] = ["not-a-dict"]
        self.assertEqual(state_imports.apply_relink_selections([{"game_id": "g", "new_path": "p"}])["skipped"], 1)

        # import_folder_path: inspect_archives=False, load_state OSError, non-dict game, raising progress_cb
        rom_dir = self.tmp / "cov_roms"
        rom_dir.mkdir()
        (rom_dir / "A.sfc").write_bytes(b"SFC")
        self.state["games"] = ["bad-entry"]
        with mock.patch("pkg.state.imports.load_state", side_effect=OSError("locked")):
            res = state_imports.import_folder_path_detailed(
                rom_dir,
                inspect_archives=None,
                progress_cb=lambda _ev: (_ for _ in ()).throw(RuntimeError("cb")),
            )
            self.assertEqual(res["added"], 1)
        res2 = state_imports.import_folder_path_detailed(rom_dir, inspect_archives=False)
        self.assertEqual(res2["skipped"], 1)

        # handlers/imports.py: raising ctx.progress, non-dict ev, post-source cancel, watch route, non-str relink_mode
        imp = _make_import_handler()
        self.state["settings"]["watch_folders"] = [str(rom_dir)]
        imp._api_post_api_import_watch({})
        self.assertEqual(imp.sent[0], 200)

        class _BoomCtx:
            job_id = "j-boom"

            def __init__(self):
                self.calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls >= 2

            def progress(self, **_kw):
                raise RuntimeError("progress boom")

        def _fake_detail(_src, progress_cb=None, **_kw):
            progress_cb("not-a-dict")
            return {
                "added": 0, "found": 0, "relinked": 0, "skipped": 0,
                "relinked_items": [], "pending_relinks": [], "ambiguous_relinks": [],
            }

        class _FakeJM:
            def __init__(self):
                self.res = None

            def submit(self, _name, worker, **_kw):
                self.res = worker(_BoomCtx())
                return {"job_id": "j-boom", "state": "cancelled"}

        fjm = _FakeJM()
        with (
            mock.patch("handlers.imports.JOB_MANAGER", fjm),
            mock.patch("handlers.imports.import_folder_path_detailed", side_effect=_fake_detail),
        ):
            imp._api_post_api_v2_import_run({"mode": "watch", "relink_mode": 123})
            self.assertEqual(imp.sent[0], 202)
            queue_import_job("folder", folder=str(rom_dir))
        self.assertEqual(fjm.res["added"], 0)

        # handlers/setup.py: run both preview and commit workers synchronously with raising progress()
        class _RaisingProgress:
            def progress(self, **_kw):
                raise RuntimeError("setup progress boom")

        class _SyncJM:
            def submit(self, _name, worker, **_kw):
                worker(_RaisingProgress())
                return {"job_id": "s1", "state": "succeeded"}

        class _MockSetup(SetupHandlers):
            def __init__(self):
                self.sent = None

            def send_json(self, code, body):
                self.sent = (code, body)

        fake_pv = {"preview_id": "pv2", "revision": 1, "expires_at": "2099-01-01", "state": "queued"}
        with (
            mock.patch("handlers.setup.JOB_MANAGER", _SyncJM()),
            mock.patch("handlers.setup.create_preview_record", return_value=fake_pv),
            mock.patch("handlers.setup.save_preview"),
            mock.patch("handlers.setup.run_scan_job", return_value={"ok": True}),
            mock.patch("handlers.setup.attach_preview_job_id", return_value=fake_pv),
            mock.patch("handlers.setup.load_preview", return_value=fake_pv),
            mock.patch("handlers.setup.commit_preview", return_value={"committed": True}),
            mock.patch("handlers.setup._preview_state_for_job", return_value="succeeded"),
        ):
            s = _MockSetup()
            s._api_post_api_v2_setup_preview({"sources": [{"path": str(rom_dir)}]})
            self.assertEqual(s.sent[0], 202)
            s._api_post_api_v2_setup_commit({"preview_id": "pv2", "revision": 1, "emulator_choices": []})
            self.assertEqual(s.sent[0], 202)

        # pkg/parity/parity_rom_detect.py: easy error/edge branches
        corrupt = self.tmp / "corrupt.zip"
        corrupt.write_bytes(b"not a zip")
        self.assertEqual(parity_rom_detect.detect_rom_platform(corrupt, {".zip": "Custom"})["reason"], "archive-unreadable")
        empty_zip = self.tmp / "empty.zip"
        with zipfile.ZipFile(empty_zip, "w"):
            pass
        self.assertEqual(parity_rom_detect.detect_rom_platform(empty_zip, {})["platform"], "Arcade")
        multi_slug_dir = self.tmp / "sony playstation 2"
        multi_slug_dir.mkdir()
        iso_in_slug = multi_slug_dir / "Mystery.iso"
        iso_in_slug.write_bytes(b"\x00" * 16)
        self.assertEqual(parity_rom_detect.detect_rom_platform(iso_in_slug, {})["platform"], "PlayStation 2")
        with open(iso_in_slug, "rb") as fh:
            reader = parity_rom_detect._Reader(fh, 16, max_offset=8)
            self.assertEqual(reader.read(-1, 4), b"")
            self.assertEqual(reader.read(0, 12), b"")
        # .7z archive with mocked member list hits non-zip cascade line
        fake_7z = self.tmp / "disc.7z"
        fake_7z.write_bytes(b"7z")
        with mock.patch.object(parity_rom_detect, "_list_members", return_value=["game.iso"]):
            self.assertEqual(parity_rom_detect.detect_rom_platform(fake_7z, {})["archive_member"], "game.iso")
        # zip where ZipFile opens failed after member list returned hits except branch
        with (
            mock.patch.object(parity_rom_detect, "_list_members", return_value=["game.iso"]),
            mock.patch("zipfile.ZipFile", side_effect=zipfile.BadZipFile("corrupt")),
        ):
            self.assertEqual(parity_rom_detect.detect_rom_platform(corrupt, {})["archive_member"], "game.iso")
        # .cue pointing at missing .bin and .sfc fallback
        cue_dir = self.tmp / "cues"
        cue_dir.mkdir()
        cue_missing = cue_dir / "miss.cue"
        cue_missing.write_text('FILE "nope.bin" BINARY\n', encoding="utf-8")
        self.assertEqual(parity_import._sheet_platform(cue_missing, {".sfc": "SNES"}, "Disc image"), "Disc image")
        cue_sfc = cue_dir / "game.cue"
        (cue_dir / "game.sfc").write_bytes(b"SFC")
        cue_sfc.write_text('FILE "game.sfc" BINARY\n', encoding="utf-8")
        self.assertEqual(parity_import._sheet_platform(cue_sfc, {".sfc": "SNES"}, "Disc image"), "SNES")
        # inspect_archives=False on .zip
        self.assertEqual(parity_rom_detect.detect_rom_platform(empty_zip, {}, inspect_archives=False)["reason"], "extension")
        # parity_import._sheet_platform with OSError from detect_rom_platform
        with mock.patch("pkg.parity.parity_rom_detect.detect_rom_platform", side_effect=OSError("io")):
            self.assertEqual(parity_import._sheet_platform(cue_sfc, {".sfc": "SNES"}, "Disc image"), "SNES")
        # parity_rom_detect.detect_rom_platform on missing file
        self.assertEqual(parity_rom_detect.detect_rom_platform(self.tmp / "no.iso", {})["platform"], "")
        # zip containing only non-rom file
        nested_zip = self.tmp / "nested.zip"
        with zipfile.ZipFile(nested_zip, "w") as zf:
            zf.writestr("folder/readme.txt", b"hi")
        self.assertIn(parity_rom_detect.detect_rom_platform(nested_zip, {})["platform"], ("", "Arcade"))
        # Additional cushion lines: _emit_progress(None), trailing slash norm, m3u/gdi archive ranks, missing cue read
        parity_import._emit_progress(None, phase="scan")
        with mock.patch("pkg.state.imports.os.path.realpath", return_value="/x/y/"):
            self.assertEqual(state_imports._normalize_local_path(str(rom_dir)), "/x/y")
        self.assertEqual(parity_rom_detect.choose_archive_member(["disc.bin", "disc.m3u"])[0], "disc.m3u")
        self.assertEqual(parity_rom_detect.choose_archive_member(["disc.bin", "disc.gdi"])[0], "disc.gdi")
        self.assertEqual(parity_rom_detect.choose_archive_member(["disc.chd", "disc.bin"])[0], "disc.chd")
        self.state["games"] = [{"game_id": "g-empty-path", "name": "Empty", "platform": "SNES", "path": ""}]
        self.assertEqual(state_imports.import_folder_path_detailed(rom_dir)["skipped"], 0)

    def test_verifier_fixes_setup_merge_relink_progress_race_and_sse_type(self):
        from handlers.imports import _initial_import_snapshot
        from pkg.parity import parity_setup_preview
        from pkg.state import imports as state_imports
        from pkg.state.operations import OperationService, SSE_EVENT_PROGRESS, reset_operation_service_for_tests

        # 1. init_import_progress_if_new must not clobber a finished snapshot for the same job_id
        race_dir = self.tmp / "race"
        state_imports.set_import_progress({"job_id": "j-race", "active": False, "state": "succeeded"}, data_dir=race_dir)
        self.assertIsNone(
            state_imports.init_import_progress_if_new({"job_id": "j-race", "active": True, "state": "queued"}, data_dir=race_dir)
        )
        kept = state_imports.get_import_progress(data_dir=race_dir)
        self.assertEqual(kept["state"], "succeeded")
        self.assertFalse(kept["active"])
        self.assertEqual(kept["type"], "import.scan")
        self.assertEqual(_initial_import_snapshot("j2", "watch", [])["type"], "import.scan")

        # 2. OperationService omits None optional fields from job.progress SSE payloads
        events = []
        reset_operation_service_for_tests()
        svc = OperationService(self.data_file)
        svc.set_event_observer(lambda ev, payload: events.append((ev, payload)))
        svc._emit_sse(
            SSE_EVENT_PROGRESS,
            {"job_id": "op-1", "type": "import.scan", "state": "running", "phase": "scanning", "current": 0, "total": 1, "message": "Scan"},
        )
        prog_events = [p for e, p in events if e == "job.progress"]
        self.assertTrue(prog_events)
        self.assertNotIn("source_path", prog_events[-1])
        self.assertNotIn("added", prog_events[-1])
        reset_operation_service_for_tests()

        # 3. Setup Center commit_preview relinks a moved local ROM without adding a duplicate launcher
        moved_dir = self.tmp / "moved_pv"
        moved_dir.mkdir()
        moved_rom = moved_dir / "Metroid.gba"
        moved_rom.write_bytes(b"GBA")
        self.state["games"] = [{
            "game_id": "g-metroid",
            "name": "Metroid",
            "platform": "Disc image",
            "path": str(self.tmp / "old_pv" / "Metroid.gba"),
            "playtime_minutes": 45,
            "applications": [],
        }]
        preview = {
            "preview_id": "pv-relink",
            "revision": 1,
            "state": "ready",
            "expires_at": "2099-01-01T00:00:00Z",
            "sources": [{"id": "s1", "type": "folder", "path": str(moved_dir)}],
            "items": [{
                "candidate_id": "i1",
                "group": "merges",
                "intended_action": "merge",
                "existing_game_target": {"game_id": "g-metroid"},
                "_game": {
                    "name": "Metroid",
                    "platform": "Game Boy Advance",
                    "path": str(moved_rom),
                    "applications": [{"name": "Launch with Imported", "path": str(moved_rom)}],
                },
            }],
            "commit_tokens": {},
        }
        with (
            mock.patch("pkg.parity.parity_setup_preview.load_preview", return_value=preview),
            mock.patch("pkg.parity.parity_setup_preview.save_preview"),
            mock.patch("pkg.parity.parity_setup_preview.revalidate_preview_record"),
            mock.patch("openbox.update_state", side_effect=self._apply_mutate),
            mock.patch("pkg.parity.parity_setup_preview.load_state", side_effect=lambda: self.state),
        ):
            res = parity_setup_preview.commit_preview(
                "pv-relink",
                revision=1,
                options={},
                emulator_choices=[],
                import_batch_id="batch-1",
                data_dir=self.data_file.parent,
            )
        self.assertEqual(res["merged"], 1)
        self.assertEqual(len(self.state["games"]), 1)
        self.assertEqual(self.state["games"][0]["path"], str(moved_rom))
        self.assertEqual(self.state["games"][0]["platform"], "Game Boy Advance")
        self.assertEqual(self.state["games"][0]["playtime_minutes"], 45)
        self.assertEqual(self.state["games"][0]["applications"], [])


if __name__ == "__main__":
    unittest.main()
