#!/usr/bin/env python3
"""Regression tests for the Python-core P2 batch 3 audit findings (PC-92 → PC-106).

One honest test per finding that reaches production code: metadata coverage,
launch id parsing, settings secrets and coupled toggles, batch media commits,
paginated library keys, repair media approval, bulk-wizard progress, media
indexes, storage/cache locking, plugin cache ordering, the auto-import and
media-queue workers, import media queueing, and session teardown.

Standalone (``python3 -B tests/test_p2_core_batch3.py``): isolated
OPENBOX_DATA_DIR, no network, dependency-free.
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

_DATA_DIR = tempfile.mkdtemp(prefix="openbox-p2-core-b3-")
os.environ["OPENBOX_DATA_DIR"] = _DATA_DIR

import openbox  # noqa: E402
import webapp_state  # noqa: E402
import catalog  # noqa: E402
import handlers.library as library_mod  # noqa: E402
import handlers.library_storage as library_storage_mod  # noqa: E402
import handlers.media as media_mod  # noqa: E402
import handlers.metadata as metadata_mod  # noqa: E402
import handlers.sessions as sessions_mod  # noqa: E402
import handlers.settings as settings_mod  # noqa: E402
import pkg.parity.parity_repair as repair_mod  # noqa: E402
import pkg.state.cache as cache_mod  # noqa: E402
import pkg.state.imports as imports_mod  # noqa: E402
import pkg.state.launch as launch_mod  # noqa: E402
import pkg.state.media_probe as media_probe_mod  # noqa: E402
import pkg.state.sse as sse_mod  # noqa: E402

DATA_DIR = Path(_DATA_DIR)
MEDIA_ROOT = DATA_DIR / "media"

MAX_SEED = {
    "active_sessions": [],
    "games": [],
    "profiles": {},
    "settings": {},
    "trash": [],
}


def seed_state(**overrides):
    """Write a fresh library and return what the store actually persisted."""
    state = json.loads(json.dumps(MAX_SEED))
    state.update(overrides)
    openbox.save_state(state)
    cache_mod.invalidate_state_cache()
    return openbox.load_state_readonly()


def live(cls):
    """A real handler instance with the socket replaced by captured output."""
    handler = cls.__new__(cls)
    handler.status = None
    handler.payload = None
    handler.headers = {}
    handler.server = SimpleNamespace(server_port=8080)

    def send_json(status, payload):
        handler.status = status
        handler.payload = payload

    def send_bytes(status, data, _content_type, **_kwargs):
        handler.status = status
        handler.payload = data

    handler.send_json = send_json
    handler.send_bytes = send_bytes
    return handler


def media_file(name):
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    path = MEDIA_ROOT / name
    path.write_bytes(b"png")
    return path


# ── PC-92: /api/metadata/status coverage counts list fields and approval ─────


class MetadataCoverageTests(unittest.TestCase):
    def test_screenshots_coverage_counts_games_with_an_existing_shot(self):
        shot = media_file("shot-1.png")
        cover = media_file("cover-1.png")
        seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "cover": str(cover),
                    "screenshots": [str(shot)],
                    "banner": "/etc/passwd",
                },
                {"name": "Quake", "path": "/games/quake.wad"},
            ]
        )
        handler = live(metadata_mod.MetadataHandlers)
        metadata_mod.MetadataHandlers._api_get_api_metadata_status(
            handler, SimpleNamespace(query="")
        )
        coverage = handler.payload["coverage"]
        self.assertEqual(coverage["games"], 2)
        self.assertEqual(coverage["with_screenshots"], 1, "a list of shots is coverage")
        self.assertEqual(coverage["with_cover"], 1)
        self.assertEqual(
            coverage["with_banner"], 0, "a raw path outside the media roots is not coverage"
        )

    def test_missing_files_are_not_coverage(self):
        seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "cover": str(MEDIA_ROOT / "gone.png"),
                    "screenshots": [str(MEDIA_ROOT / "gone-shot.png")],
                }
            ]
        )
        handler = live(metadata_mod.MetadataHandlers)
        metadata_mod.MetadataHandlers._api_get_api_metadata_status(
            handler, SimpleNamespace(query="")
        )
        coverage = handler.payload["coverage"]
        self.assertEqual(coverage["with_cover"], 0)
        self.assertEqual(coverage["with_screenshots"], 0)


# ── PC-93: launch id parsing ─────────────────────────────────────────────────


class SessionLaunchIdTests(unittest.TestCase):
    def test_whitespace_game_id_is_rejected_instead_of_launching_the_first_game(self):
        seed_state(games=[{"name": "Doom", "path": "/games/doom.wad"}])
        handler = live(sessions_mod.SessionHandlers)
        with mock.patch.object(sessions_mod, "start_game") as start:
            with self.assertRaises(ValueError):
                sessions_mod.SessionHandlers.launch(handler, {"game_id": "   "})
        start.assert_not_called()

    def test_null_legacy_id_does_not_reject_a_valid_game_id(self):
        state = seed_state(
            games=[
                {"name": "Doom", "path": "/games/doom.wad"},
                {"name": "Quake", "path": "/games/quake.wad"},
            ]
        )
        game_id = str(state["games"][1]["game_id"])
        handler = live(sessions_mod.SessionHandlers)
        with mock.patch.object(sessions_mod, "start_game", return_value={}) as start:
            sessions_mod.SessionHandlers.launch(
                handler, {"game_id": game_id, "legacy_id": None}
            )
        self.assertEqual(handler.status, 200)
        self.assertEqual(start.call_args.args[0], 1)
        self.assertEqual(start.call_args.kwargs["stable_game_id"], game_id)

    def test_legacy_id_null_without_a_game_id_is_a_client_error(self):
        seed_state(games=[{"name": "Doom", "path": "/games/doom.wad"}])
        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(ValueError):
            sessions_mod.SessionHandlers.launch(handler, {"legacy_id": None})
        from api_errors import BadRequest

        with self.assertRaises(BadRequest):
            sessions_mod.SessionHandlers.launch(handler, {"legacy_id": "not-a-number"})


# ── PC-94: secrets, coupled mood toggles, bounded attract delay, columns ─────


class SettingsSecretTests(unittest.TestCase):
    def test_null_password_keeps_the_stored_secret(self):
        seed_state(settings={"gameyfin_password": "s3cret"})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(handler, {"gameyfin_password": None})
        stored = openbox.load_state_readonly()["settings"]
        self.assertEqual(stored["gameyfin_password"], "s3cret")

    def test_blank_password_keeps_the_stored_secret(self):
        seed_state(settings={"obs_websocket_password": "obs-pass"})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(
            handler, {"obs_websocket_password": "   "}
        )
        stored = openbox.load_state_readonly()["settings"]
        self.assertEqual(stored["obs_websocket_password"], "obs-pass")

    def test_a_real_password_replaces_the_stored_secret(self):
        seed_state(settings={"gameyfin_password": "old"})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(
            handler, {"gameyfin_password": "new-pass"}
        )
        stored = openbox.load_state_readonly()["settings"]
        self.assertEqual(stored["gameyfin_password"], "new-pass")

    def test_null_stored_password_is_not_the_string_none(self):
        cleaned = settings_mod.clean_settings({"gameyfin_password": None})
        self.assertEqual(cleaned["gameyfin_password"], "")
        cleaned = settings_mod.clean_settings({"obs_websocket_password": None})
        self.assertEqual(cleaned["obs_websocket_password"], "")


class SettingsMoodPairTests(unittest.TestCase):
    def test_partial_save_turns_bigbox_mood_off_with_desktop_mood(self):
        seed_state(settings={"mood_match_enabled": True, "mood_match_bigbox": True})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(handler, {"mood_match_enabled": False})
        stored = openbox.load_state_readonly()["settings"]
        self.assertIs(stored["mood_match_enabled"], False)
        self.assertIs(
            stored["mood_match_bigbox"], False, "bigbox mood cannot outlive desktop mood"
        )

    def test_enabling_desktop_mood_alone_keeps_bigbox_off(self):
        seed_state(settings={"mood_match_enabled": False, "mood_match_bigbox": False})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(handler, {"mood_match_enabled": True})
        stored = openbox.load_state_readonly()["settings"]
        self.assertIs(stored["mood_match_enabled"], True)
        self.assertIs(stored["mood_match_bigbox"], False)


class SettingsBoundsTests(unittest.TestCase):
    def test_attract_mode_seconds_is_clamped_to_the_documented_range(self):
        self.assertEqual(settings_mod.clean_settings({"attract_mode_seconds": 999999})["attract_mode_seconds"], 3600)
        self.assertEqual(settings_mod.clean_settings({"attract_mode_seconds": -5})["attract_mode_seconds"], 0)
        self.assertEqual(settings_mod.clean_settings({"attract_mode_seconds": 120})["attract_mode_seconds"], 120)

    def test_list_columns_never_splits_a_string_into_characters(self):
        cleaned = settings_mod.clean_settings({"list_columns": "name,platform"})
        self.assertEqual(cleaned["list_columns"], ["name", "platform"])

    def test_list_columns_rejects_non_iterables_without_a_500(self):
        cleaned = settings_mod.clean_settings({"list_columns": 5})
        self.assertEqual(cleaned["list_columns"], list(settings_mod.LIST_COLUMNS_DEFAULT))
        cleaned = settings_mod.clean_settings({"list_columns": None})
        self.assertEqual(cleaned["list_columns"], list(settings_mod.LIST_COLUMNS_DEFAULT))

    def test_list_columns_dedupes_and_caps(self):
        cleaned = settings_mod.clean_settings(
            {"list_columns": ["name", "name", "platform"] + [f"c{i}" for i in range(30)]}
        )
        self.assertEqual(cleaned["list_columns"][:3], ["name", "platform", "c0"])
        self.assertEqual(len(cleaned["list_columns"]), 12)


# ── PC-95: one deleted game must not roll back the whole batch ───────────────


class BatchMediaDeletedGameTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.database = self.root / "metadata.db"
        self.database.write_bytes(b"stub")
        self.state = {
            "games": [
                {"game_id": "g1", "name": "G1", "import_batch_id": "b1", "launchbox_db_id": "10"},
                {"game_id": "g2", "name": "G2", "import_batch_id": "b1", "launchbox_db_id": "11"},
            ],
            "settings": {},
        }
        # g2 is deleted between the scrape and the commit.
        self.committed = {
            "games": [{"game_id": "g1", "name": "G1", "import_batch_id": "b1", "launchbox_db_id": "10"}],
            "settings": {},
        }

    def test_a_deleted_game_does_not_discard_the_rest_of_the_batch(self):
        def fake_apply(game, _database, database_id, _types, _root, _overwrite):
            return dict(game, cover=f"/new/{database_id}.png")

        def fake_transact(mutator):
            mutator(self.committed)
            return (self.committed, None)

        with mock.patch.object(metadata_mod, "_wait_for_match_job", return_value="done"), \
             mock.patch.object(metadata_mod, "METADATA_DATABASE", self.database), \
             mock.patch.object(metadata_mod, "load_state", return_value=self.state), \
             mock.patch.object(metadata_mod, "DATA", self.root / "library.json"), \
             mock.patch.object(metadata_mod, "apply_game_metadata", side_effect=fake_apply), \
             mock.patch.object(metadata_mod, "transact_state", side_effect=fake_transact), \
             mock.patch.object(metadata_mod, "bump_media_epoch") as bump, \
             mock.patch.object(metadata_mod, "_auto_scrape_steamgrid_fill", return_value={"filled": 0}):
            summary = metadata_mod._auto_scrape_media_worker(None, "b1", ["cover"], False)

        self.assertEqual(summary["lbdb"]["updated"], 1)
        self.assertEqual(self.committed["games"][0]["cover"], "/new/10.png")
        self.assertTrue(
            any("no longer in the library" in error for error in summary["lbdb"]["errors"]),
            summary["lbdb"]["errors"],
        )
        bump.assert_called_once()


# ── PC-96: a page carries every sibling key of the full projection ──────────


class PaginatedLibraryTests(unittest.TestCase):
    def test_paginated_page_keeps_the_shelf_collections_and_discovery(self):
        seed_state(
            games=[
                {"name": "Doom", "path": "/games/doom.wad"},
                {"name": "Quake", "path": "/games/quake.wad"},
            ],
            settings={"ra_hardcore": True},
            ui_state={"continue_shelf": {"revision": 3, "pins": []}},
            smart_collections=[{"name": "Unplayed", "rules": {}}],
        )
        handler = live(library_mod.LibraryHandlers)
        library_mod.LibraryHandlers._api_get_api_library(
            handler, SimpleNamespace(query="offset=0&limit=1")
        )
        payload = handler.payload
        self.assertEqual(len(payload["games"]), 1)
        self.assertEqual(payload["total_count"], 2)
        for key in (
            "continue_shelf",
            "smart_collections",
            "discovery",
            "ra_hardcore",
            "playlists",
            "filter_presets",
            "settings",
            "media_epoch",
            "ra_configured",
            "startup_errors",
            "source_labels",
        ):
            self.assertIn(key, payload, f"paginated /api/library dropped {key}")
        self.assertIs(payload["ra_hardcore"], True)


# ── PC-97: repair apply approves media paths and bumps the media epoch ──────


class RepairApplyMediaTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)
        (self.folder / "cover.png").write_bytes(b"png")

    def test_apply_repair_skips_media_outside_the_approved_roots(self):
        missing = str(MEDIA_ROOT / "gone.png")
        state = {"games": [{"game_id": "g1", "name": "Doom", "cover": missing}]}
        rows = [{"id": 0, "game_id": "g1", "field": "cover", "from": missing, "path": str(self.folder / "cover.png")}]

        def approve(path):
            raise ValueError("outside an approved OpenBox media directory")

        result = repair_mod.apply_repair(state, rows, approve_media=approve)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "unapproved_media")
        self.assertEqual(state["games"][0]["cover"], str(MEDIA_ROOT / "gone.png"))

    def test_apply_repair_accepts_an_approved_media_path(self):
        target = media_file("relinked-cover.png")
        missing = str(MEDIA_ROOT / "gone.png")
        state = {"games": [{"game_id": "g1", "name": "Doom", "cover": missing}]}
        rows = [{"id": 0, "game_id": "g1", "field": "cover", "from": missing, "path": str(target)}]
        result = repair_mod.apply_repair(
            state, rows, approve_media=lambda path: str(Path(path).resolve())
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(state["games"][0]["cover"], str(target.resolve()))

    def test_apply_repair_leaves_game_paths_alone(self):
        """`path` is a game executable, not media: no media root applies."""
        executable = self.folder / "doom.sh"
        executable.write_bytes(b"#!/bin/sh\n")
        state = {"games": [{"game_id": "g1", "name": "Doom", "path": "/old/doom.sh"}]}
        rows = [{"id": 0, "game_id": "g1", "field": "path", "from": "/old/doom.sh", "path": str(executable)}]
        result = repair_mod.apply_repair(
            state, rows, approve_media=lambda _path: (_ for _ in ()).throw(ValueError("nope"))
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(state["games"][0]["path"], str(executable))

    def test_repair_apply_route_bumps_the_media_epoch(self):
        source = MEDIA_ROOT / "repair-src"
        source.mkdir(parents=True, exist_ok=True)
        (source / "cover.png").write_bytes(b"png")
        seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "cover": str(MEDIA_ROOT / "missing" / "cover.png"),
                }
            ]
        )
        handler = live(library_mod.LibraryHandlers)
        with mock.patch.object(library_mod, "bump_media_epoch") as bump:
            library_mod.LibraryHandlers._api_post_api_v2_library_repair_apply(
                handler, {"folder": str(source)}
            )
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.payload["updated"], 1)
        bump.assert_called_once()


# ── PC-98: bulk wizard honours progress_values; MEDIA_FIELDS is complete ─────


class BulkWizardProgressTests(unittest.TestCase):
    def test_bulk_wizard_rejects_a_retired_progress_value(self):
        seed_state(
            games=[{"name": "Doom", "path": "/games/doom.wad"}],
            settings={"progress_values": ["Playing", "Beaten"]},
        )
        handler = live(library_mod.LibraryHandlers)
        with self.assertRaises(ValueError):
            library_mod.LibraryHandlers.bulk_wizard(
                handler, {"ids": [0], "changes": {"progress": "Abandoned"}}
            )

    def test_bulk_wizard_accepts_a_whitelisted_progress_value(self):
        seed_state(
            games=[{"name": "Doom", "path": "/games/doom.wad"}],
            settings={"progress_values": ["Playing", "Beaten"]},
        )
        handler = live(library_mod.LibraryHandlers)
        library_mod.LibraryHandlers.bulk_wizard(
            handler, {"ids": [0], "changes": {"progress": "Beaten"}}
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(openbox.load_state_readonly()["games"][0]["progress"], "Beaten")


class MediaFieldsTests(unittest.TestCase):
    def test_catalog_media_fields_cover_every_video_field(self):
        for field in ("video_snap", "video_theme", "video_trailer", "video_recording"):
            self.assertIn(field, catalog.MEDIA_FIELDS)

    def test_game_media_paths_includes_video_captures(self):
        game = {
            "name": "Doom",
            "video_snap": "/media/snap.mp4",
            "video_theme": "/media/theme.mp4",
            "video_trailer": "/media/trailer.mp4",
            "video_recording": "/media/recording.mp4",
        }
        paths = catalog.game_media_paths(game)
        for path in game.values():
            if str(path).endswith(".mp4"):
                self.assertIn(path, paths)


# ── PC-99: negative media indexes; launch_extra directories/documents ───────


class MediaIndexTests(unittest.TestCase):
    def test_negative_screenshot_index_is_not_served(self):
        from api_errors import MediaNotFound

        seed_state(
            games=[
                {"name": "Doom", "path": "/games/doom.wad", "screenshots": [str(media_file("s.png"))]}
            ]
        )
        handler = live(media_mod.MediaHandlers)
        with self.assertRaises(MediaNotFound):
            media_mod.MediaHandlers._api_get_api_media(
                handler, SimpleNamespace(query="kind=screenshot&index=-1")
            )

    def test_negative_clip_index_is_not_served(self):
        from api_errors import MediaNotFound

        seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "clips": [{"path": str(media_file("clip.mp4"))}],
                }
            ]
        )
        handler = live(media_mod.MediaHandlers)
        with self.assertRaises(MediaNotFound):
            media_mod.MediaHandlers._api_get_api_media(
                handler, SimpleNamespace(query="kind=clip&index=-1")
            )


class LaunchExtraTests(unittest.TestCase):
    def _seed(self, extra_kind, extra_path):
        state = seed_state(
            games=[{"name": "Doom", "path": "/games/doom.wad", extra_kind: [{"name": "x", "path": extra_path}]}]
        )
        return str(state["games"][0]["game_id"])

    def test_a_directory_is_not_a_launchable_extra(self):
        directory = MEDIA_ROOT / "folder"
        directory.mkdir(parents=True, exist_ok=True)
        game_id = self._seed("applications", str(directory))
        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(FileNotFoundError):
            sessions_mod.SessionHandlers.launch_extra(
                handler, {"game_id": game_id, "kind": "applications", "index": 0}
            )

    def test_documents_must_be_approved_media_paths(self):
        from api_errors import BadRequest

        outside = Path(tempfile.mkdtemp(prefix="openbox-doc-")) / "manual.pdf"
        outside.write_bytes(b"pdf")
        game_id = self._seed("documents", str(outside))
        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(BadRequest):
            sessions_mod.SessionHandlers.launch_extra(
                handler, {"game_id": game_id, "kind": "documents", "index": 0}
            )


# ── PC-100: metadata sqlite errors, recovery and move locking ───────────────


class MetadataDatabaseErrorTests(unittest.TestCase):
    def test_unreadable_metadata_database_is_a_conflict_not_a_500(self):
        from api_errors import Conflict

        with mock.patch.object(
            metadata_mod.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")
        ):
            with self.assertRaises(Conflict):
                metadata_mod._lbdb_media_candidates(1, {"BoxFront": "cover"})


class RecoverStateLockTests(unittest.TestCase):
    def test_recovery_invalidates_every_cache(self):
        seed_state()
        handler = live(sessions_mod.SessionHandlers)
        locked = {}

        def fake_recover():
            locked["held"] = cache_mod.STATE_LOCK.locked()
            return openbox.load_state_readonly()

        with mock.patch.object(sessions_mod, "recover_library_state", side_effect=fake_recover), \
             mock.patch.object(cache_mod, "invalidate_state_cache") as invalidate, \
             mock.patch.object(sessions_mod, "bump_media_epoch") as bump, \
             mock.patch.object(sessions_mod, "clear_file_probe_cache") as probe:
            sessions_mod.SessionHandlers.recover_state(handler, {})

        self.assertTrue(locked["held"], "recovery must own STATE_LOCK while it rewrites state")
        invalidate.assert_called_once()
        probe.assert_called_once()
        bump.assert_called_once()
        self.assertEqual(handler.status, 200)


class MoveApplyLockTests(unittest.TestCase):
    def test_move_apply_uses_the_transaction_helper(self):
        seed_state()
        folder = Path(tempfile.mkdtemp(prefix="openbox-move-"))
        live_handler = SimpleNamespace(status=None, payload=None)

        def send_json(status, payload):
            live_handler.status = status
            live_handler.payload = payload

        live_handler.send_json = send_json
        calls = []

        def fake_transact(mutator):
            calls.append(mutator)
            return (openbox.load_state_readonly(), {"ok": True})

        with mock.patch.object(library_storage_mod, "transact_state", side_effect=fake_transact):
            library_storage_mod.move_apply(
                live_handler, {"old_root": str(folder), "new_root": str(folder), "plan_id": "p1"}
            )
        self.assertEqual(len(calls), 1, "move_apply must run inside transact_state")
        self.assertEqual(live_handler.status, 200)


# ── PC-102: plugin library lock order, context, epoch guard ─────────────────


class PluginLibraryLockTests(unittest.TestCase):
    def setUp(self):
        seed_state(games=[{"name": "Doom", "path": "/games/doom.wad"}])
        self._saved_cache = dict(cache_mod.PLUGIN_LIBRARY_CACHE)
        self._saved_epoch = dict(cache_mod.PLUGIN_EPOCH)
        self.addCleanup(self._restore)

    def _restore(self):
        cache_mod.PLUGIN_LIBRARY_CACHE.update(self._saved_cache)
        cache_mod.PLUGIN_EPOCH.update(self._saved_epoch)
        cache_mod._PLUGIN_REFRESH_IN_PROGRESS["value"] = False

    def test_run_plugins_is_never_called_while_holding_the_library_lock(self):
        seen = {}

        def fake_run(_directory, _hook, payload):
            seen["locked"] = cache_mod.PLUGIN_LIBRARY_LOCK.locked()
            return payload

        cache_mod.PLUGIN_LIBRARY_CACHE.update({"at": 0.0, "payload": None, "epoch": 0})
        with mock.patch.object(webapp_state, "run_plugins", side_effect=fake_run):
            cache_mod._build_public_state()
        self.assertIs(seen["locked"], False, "run_plugins must run outside PLUGIN_LIBRARY_LOCK")

    def test_background_refresh_inherits_the_public_state_context(self):
        done = threading.Event()
        seen = {}

        def fake_run(_directory, _hook, payload):
            if threading.current_thread().name == "plugin-library-refresh":
                seen["building"] = cache_mod.BUILDING_PUBLIC_STATE.get()
                done.set()
            return payload

        with mock.patch.object(webapp_state, "run_plugins", side_effect=fake_run):
            cache_mod._build_public_state()
            cache_mod.PLUGIN_LIBRARY_CACHE["at"] = 0.0
            token = cache_mod.BUILDING_PUBLIC_STATE.set(True)
            try:
                cache_mod._build_public_state()
            finally:
                cache_mod.BUILDING_PUBLIC_STATE.reset(token)
            self.assertTrue(done.wait(5), "the background refresh never ran")
        self.assertIs(seen["building"], True)

    def test_epoch_bump_takes_the_epoch_lock(self):
        acquisitions = []

        class RecordingLock:
            def __enter__(self):
                acquisitions.append(1)

            def __exit__(self, *_exc):
                return False

        before = cache_mod.PLUGIN_EPOCH["value"]
        with mock.patch.object(cache_mod, "PLUGIN_EPOCH_LOCK", RecordingLock()):
            cache_mod.CACHE_EPOCH._invalidate_all(bump_plugin=True)
        self.assertEqual(cache_mod.PLUGIN_EPOCH["value"], before + 1)
        self.assertEqual(len(acquisitions), 1, "PLUGIN_EPOCH must be bumped under its lock")


# ── PC-103: the auto-import worker survives a bad importer ──────────────────


class AutoImportResilienceTests(unittest.TestCase):
    def setUp(self):
        imports_mod.WATCH_STOP.clear()
        self.addCleanup(imports_mod.WATCH_STOP.clear)

    def test_wait_returns_promptly_when_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        started = time.monotonic()
        self.assertTrue(imports_mod._wait_for_next_tick(300, cancel))
        self.assertLess(time.monotonic() - started, 2.0, "a cancelled worker must not sleep 300 s")

    def test_wait_returns_promptly_when_the_watcher_stops(self):
        imports_mod.WATCH_STOP.set()
        started = time.monotonic()
        self.assertTrue(imports_mod._wait_for_next_tick(300, None))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_non_dict_storefront_config_does_not_kill_the_tick(self):
        seed_state(games=[], settings={"storefront_auto_import": "steam"})
        self.assertEqual(imports_mod._auto_import_tick(None), 0)

    def test_a_lutris_subprocess_error_stays_inside_the_tick(self):
        seed_state(
            games=[],
            settings={"storefront_auto_import": {"lutris": {"enabled": True}}},
        )
        with mock.patch.object(
            imports_mod, "import_lutris", side_effect=subprocess.TimeoutExpired("lutris", 5)
        ):
            self.assertEqual(imports_mod._auto_import_tick(None), 0)

    def test_the_worker_keeps_ticking_after_a_failed_tick(self):
        calls = {"n": 0}

        def fake_wait(_delay, _cancel=None):
            calls["n"] += 1
            return calls["n"] > 3

        ticks = {"n": 0}

        def fake_tick(_cancel=None):
            ticks["n"] += 1
            raise RuntimeError("importer exploded")

        with mock.patch.object(imports_mod, "_wait_for_next_tick", side_effect=fake_wait), \
             mock.patch.object(imports_mod, "_auto_import_tick", side_effect=fake_tick):
            imports_mod.auto_import_worker()
        self.assertEqual(ticks["n"], 3, "the worker must survive a failing tick")


# ── PC-104: the media queue worker handle is shared under one lock ──────────


class MediaWorkerStateTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(imports_mod._MEDIA_WORKER)
        self.addCleanup(self._restore)

    def _restore(self):
        imports_mod._MEDIA_WORKER.clear()
        imports_mod._MEDIA_WORKER.update(self._saved)

    def test_an_exited_paused_worker_reports_stopped(self):
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        pause = threading.Event()
        pause.set()
        imports_mod._MEDIA_WORKER.update(
            {"thread": thread, "pause": pause, "cancel": threading.Event()}
        )
        state = imports_mod.media_queue_worker_state()
        self.assertEqual(state["state"], "stopped")
        self.assertFalse(state["running"])
        self.assertIs(state["paused"], True)

    def test_an_exited_cancelled_worker_still_reports_cancelled(self):
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        cancel = threading.Event()
        cancel.set()
        imports_mod._MEDIA_WORKER.update(
            {"thread": thread, "pause": threading.Event(), "cancel": cancel}
        )
        self.assertEqual(imports_mod.media_queue_worker_state()["state"], "cancelled")

    @staticmethod
    def _race_starts(release, started):
        """Eight callers start the worker at the same instant."""
        imports_mod._MEDIA_WORKER.update({"thread": None, "cancel": None, "pause": None})
        barrier = threading.Barrier(8)
        workers = []

        def start(barrier=barrier, workers=workers):
            barrier.wait(5)
            workers.append(imports_mod.start_media_queue_worker())

        def fake_worker(**_kwargs):
            started.append(1)
            release.wait(5)

        callers = [threading.Thread(target=start) for _ in range(8)]
        with mock.patch.object(imports_mod, "media_queue_worker", side_effect=fake_worker):
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join(timeout=5)
            release.set()
            for worker in {id(thread): thread for thread in workers}.values():
                worker.join(timeout=5)
        return workers

    def test_concurrent_starts_share_one_worker(self):
        release = threading.Event()
        started = []
        for _ in range(5):
            release.clear()
            started.clear()
            workers = self._race_starts(release, started)
            self.assertEqual(len(started), 1, "concurrent starts must not spawn duplicate workers")
            self.assertEqual(len({id(worker) for worker in workers}), 1)

    def test_start_replaces_an_already_cancelled_event(self):
        release = threading.Event()

        def fake_worker(**kwargs):
            release.wait(5)

        stale = threading.Event()
        stale.set()
        imports_mod._MEDIA_WORKER.update({"thread": None, "cancel": None, "pause": None})
        with mock.patch.object(imports_mod, "media_queue_worker", side_effect=fake_worker):
            thread = imports_mod.start_media_queue_worker(cancel_event=stale)
            try:
                self.assertFalse(
                    imports_mod._MEDIA_WORKER["cancel"].is_set(),
                    "a resumed worker must not start already-cancelled",
                )
            finally:
                release.set()
                thread.join(timeout=5)


# ── PC-105: auto-import does not re-queue unchanged matched games ───────────


class MergeImportedQueueTests(unittest.TestCase):
    def test_a_repeated_identical_import_does_not_requeue_media(self):
        seed_state(
            games=[
                {
                    "name": "Team Fortress 2",
                    "path": "/steam/tf2",
                    "steam_app_id": "440",
                    "launchbox_db_id": "1",
                    "source": "steam",
                }
            ]
        )
        imported = [
            {
                "name": "Team Fortress 2",
                "path": "/steam/tf2",
                "steam_app_id": "440",
                "install_dir": "/steam/tf2",
                "source": "steam",
                "store_installed": True,
            }
        ]
        identity = lambda game: ("steam", str(game.get("steam_app_id", "")))  # noqa: E731
        with mock.patch.object(imports_mod, "enqueue_import_media") as enqueue:
            imports_mod.merge_imported_games(imported, identity)
            first_calls = enqueue.call_count
            imports_mod.merge_imported_games(imported, identity)
            second_calls = enqueue.call_count
        self.assertEqual(
            second_calls, first_calls,
            "an unchanged re-match must not re-enqueue media on every tick",
        )

    def test_a_changed_merge_still_queues_media(self):
        seed_state(
            games=[
                {
                    "name": "Team Fortress 2",
                    "path": "/steam/tf2",
                    "steam_app_id": "440",
                    "launchbox_db_id": "1",
                    "source": "steam",
                }
            ]
        )
        identity = lambda game: ("steam", str(game.get("steam_app_id", "")))  # noqa: E731
        imports_mod.merge_imported_games(
            [{"name": "Team Fortress 2", "steam_app_id": "440", "source": "steam"}], identity
        )
        with mock.patch.object(imports_mod, "enqueue_import_media") as enqueue:
            imports_mod.merge_imported_games(
                [
                    {
                        "name": "Team Fortress 2",
                        "steam_app_id": "440",
                        "source": "steam",
                        "install_dir": "/steam/tf2",
                        "store_installed": True,
                    }
                ],
                identity,
            )
        self.assertEqual(enqueue.call_count, 1, "a real change still needs fresh media")


# ── PC-106: session teardown publishes the stop and releases the replay ─────


class FinishSessionTeardownTests(unittest.TestCase):
    def setUp(self):
        seed_state(
            games=[{"game_id": "g1", "name": "Game", "path": "/bin/true"}],
            settings={"track_session_history": True},
            active_sessions=[{"launch_id": "fin-err"}],
        )
        self.state = copy.deepcopy(dict(openbox.load_state_readonly()))
        webapp_state.RUNNING["fin-err"] = {
            "stable_game_id": "g1",
            "game": "Game",
            "game_path": "/bin/true",
            "replay_buffer_armed": True,
            "replay_buffer_owned": True,
        }
        self.addCleanup(lambda: webapp_state.RUNNING.pop("fin-err", None))

    def test_an_early_failure_still_releases_the_replay_and_publishes_stopped(self):
        import datetime

        lease = mock.MagicMock()
        process = mock.MagicMock()
        events = []

        def fake_session_event(kind, *_args, **_kwargs):
            events.append(kind)

        def update_state(mutator):
            mutator(self.state)

        with mock.patch.object(webapp_state, "load_state", return_value=self.state), \
             mock.patch.object(webapp_state, "update_state", side_effect=update_state), \
             mock.patch.object(
                 webapp_state, "wait_for_exit", side_effect=RuntimeError("watcher died")
             ), \
             mock.patch.object(launch_mod, "_release_obs_replay") as release, \
             mock.patch.object(webapp_state, "session_event", side_effect=fake_session_event), \
             mock.patch.object(webapp_state, "_publish_session_event") as publish, \
             mock.patch.object(webapp_state, "run_plugins"), \
             mock.patch.object(webapp_state, "sync_cloud"):
            os.environ.pop("OPENBOX_SAFE_MODE", None)
            with self.assertRaises(RuntimeError):
                webapp_state.finish_session("fin-err", 0, datetime.datetime.now(), process, lease)

        release.assert_called_once()
        self.assertEqual(release.call_args.kwargs.get("owned"), True)
        self.assertIn("stopped", events)
        publish.assert_called_once()
        lease.restore.assert_called_once()
        self.assertNotIn("fin-err", webapp_state.RUNNING)

    def test_end_of_session_decisions_use_fresh_settings(self):
        """The recap/privacy gate must read the settings as they are now.

        The launch-time snapshot said recaps were on; the user turned them off
        during a long session. The committed history row has to record the
        suppression, which only happens when the close re-reads state.
        """
        import datetime

        launch_settings = {
            "track_session_history": True,
            "session_recap_enabled": True,
            "save_management_enabled": True,
        }
        self.state["settings"] = {
            "track_session_history": True,
            "session_recap_enabled": False,
            "save_management_enabled": False,
        }
        reads = {"n": 0}

        def fake_load():
            reads["n"] += 1
            if reads["n"] == 1:
                return dict(self.state, settings=launch_settings)
            return self.state

        lease = mock.MagicMock()
        process = mock.MagicMock()
        with mock.patch.object(webapp_state, "load_state", side_effect=fake_load), \
             mock.patch.object(webapp_state, "update_state", side_effect=lambda m: m(self.state)), \
             mock.patch.object(webapp_state, "wait_for_exit", return_value=0), \
             mock.patch.object(webapp_state, "session_event"), \
             mock.patch.object(webapp_state, "_publish_session_event"), \
             mock.patch.object(webapp_state, "run_plugins"), \
             mock.patch.object(webapp_state, "sync_cloud"):
            os.environ.pop("OPENBOX_SAFE_MODE", None)
            webapp_state.finish_session("fin-err", 0, datetime.datetime.now(), process, lease)
        self.assertGreater(reads["n"], 1, "the close path must re-read settings from state")
        self.assertIs(self.state["history"][-1]["recap_suppressed"], True)


class RecapCachePathTests(unittest.TestCase):
    def test_ra_cache_snapshot_rejects_a_traversing_game_id(self):
        self.assertEqual(sse_mod.ra_cache_snapshot(DATA_DIR, "../../etc/passwd"), {})

    def test_ra_cache_snapshot_reads_a_normal_game_id(self):
        cache_dir = DATA_DIR / "cache" / "retroachievements"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "g1.json").write_text(json.dumps({"earned": 3}), encoding="utf-8")
        self.assertEqual(sse_mod.ra_cache_snapshot(DATA_DIR, "g1"), {"earned": 3})


class SteamMetadataHardeningTests(unittest.TestCase):
    def test_non_ascii_digits_are_not_a_steam_app_id(self):
        game = {"steam_app_id": "４４０"}
        with self.assertRaises(ValueError):
            media_probe_mod.update_steam_metadata(game)

    def test_null_steam_payload_is_a_value_error(self):
        game = {"steam_app_id": "440"}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(media_probe_mod, "guarded_urlopen", return_value=FakeResponse()), \
             mock.patch.object(media_probe_mod, "read_limited", return_value=b"null"):
            with self.assertRaises(ValueError):
                media_probe_mod.update_steam_metadata(game)

    def test_null_lists_and_dates_do_not_crash(self):
        game = {"steam_app_id": "440", "name": "Team Fortress 2"}
        payload = json.dumps(
            {
                "440": {
                    "success": True,
                    "data": {
                        "name": "Team Fortress 2",
                        "developers": None,
                        "publishers": None,
                        "genres": [{"id": "1", "description": "Action"}],
                        "release_date": None,
                        "short_description": None,
                    },
                }
            }
        ).encode()

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with mock.patch.object(media_probe_mod, "guarded_urlopen", return_value=FakeResponse()), \
             mock.patch.object(media_probe_mod, "read_limited", return_value=payload), \
             mock.patch.object(media_probe_mod, "download_image", side_effect=OSError("offline")):
            media_probe_mod.update_steam_metadata(game)
        self.assertEqual(game["genre"], "Action")
        self.assertEqual(game["year"], "")
        self.assertEqual(game["developer"], "")


class BackupSymlinkTests(unittest.TestCase):
    def test_a_symlinked_parent_component_is_rejected(self):
        link = DATA_DIR / "linked-backups"
        target = DATA_DIR / "real-backups"
        target.mkdir(parents=True, exist_ok=True)
        (target / "archive.zip").write_bytes(b"zip")
        if not link.exists():
            link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            media_probe_mod.approved_backup_file(str(link / "archive.zip"))


if __name__ == "__main__":
    unittest.main()
