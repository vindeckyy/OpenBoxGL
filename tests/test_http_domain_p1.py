#!/usr/bin/env python3
"""Regression tests for the P1 Rust-HTTP / domain hardening batch (RH-14 → RH-28).

One honest test per finding that reaches production code: field cleanup, shelf entry
identity, saves/add path validation, settings numeric guards, the museum kiosk PIN,
the native-host-flags mirror, media bulk/metadata write-back, theme selection, extra
launching and ScreenScraper ROM-path validation.

Standalone (``python3 -B tests/test_http_domain_p1.py``): isolated OPENBOX_DATA_DIR,
no network, dependency-free.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

_DATA_DIR = tempfile.mkdtemp(prefix="openbox-http-domain-p1-")
os.environ["OPENBOX_DATA_DIR"] = _DATA_DIR

import openbox  # noqa: E402
import handlers.data as data_mod  # noqa: E402
import handlers.extensions as extensions_mod  # noqa: E402
import handlers.library as library_mod  # noqa: E402
import handlers.media as media_mod  # noqa: E402
import handlers.pins as pins_mod  # noqa: E402
import handlers.screenscraper as screenscraper_mod  # noqa: E402
import handlers.sessions as sessions_mod  # noqa: E402
import handlers.settings as settings_mod  # noqa: E402


MAX_SEED = {
    "active_sessions": [],
    "games": [],
    "profiles": {},
    "settings": {},
    "trash": [],
}


def seed_state(**overrides):
    """Write a fresh library and return what the store actually persisted.

    The store assigns canonical ``game_id``s on save, so tests must read them back
    instead of assuming their seed ids survived.
    """
    state = json.loads(json.dumps(MAX_SEED))
    state.update(overrides)
    openbox.save_state(state)
    return openbox.load_state_readonly()


def live(cls):
    """A real handler instance with the socket replaced by captured output."""

    handler = cls.__new__(cls)
    handler.status = None
    handler.payload = None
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


# ── RH-14: clean_game_fields keeps flags and notes typed ──────────────────────


class CleanGameFieldsTypingTests(unittest.TestCase):
    def test_false_flag_stays_a_boolean(self):
        game = library_mod._clean_game_fields({"name": "Shelf", "manual_entry": False})
        self.assertIs(game["manual_entry"], False)

    def test_truthy_string_flags_are_coerced(self):
        game = library_mod._clean_game_fields({"name": "Shelf", "owned": "yes"})
        self.assertIs(game["owned"], True)
        self.assertIs(
            library_mod._clean_game_fields({"name": "x", "owned": "false"})["owned"], False
        )

    def test_structured_notes_survive_a_save(self):
        entries = [{"ts": "2026-01-01T00:00:00", "text": "first"}]
        game = library_mod._clean_game_fields({"name": "Shelf", "notes": entries})
        self.assertEqual(game["notes"], entries)

    def test_null_clears_and_containers_are_ignored(self):
        game = library_mod._clean_game_fields(
            {"name": "Shelf", "year": None, "genre": ["RPG"]}
        )
        self.assertEqual(game["year"], "")
        self.assertNotIn("genre", game)


# ── RH-21: shelf entry identity, price clearing, stale pins ───────────────────


class ManualEntryTests(unittest.TestCase):
    def test_manual_entry_returns_a_game_id(self):
        seed_state()
        handler = live(library_mod.LibraryHandlers)
        handler.on_api_post_api_v2_library_manual_entry = None
        library_mod.LibraryHandlers._api_post_api_v2_library_manual_entry(
            handler, {"game": {"name": "Board Game", "platform": "Tabletop"}}
        )
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.payload["ok"])
        game_id = handler.payload["game_id"]
        self.assertTrue(game_id)
        stored = openbox.load_state_readonly()["games"]
        self.assertEqual([g["game_id"] for g in stored], [game_id])

    def test_manual_entry_update_can_clear_the_price(self):
        state = seed_state(
            games=[
                {
                    "name": "Board Game",
                    "manual_entry": True,
                    "path": "",
                    "price_paid_cents": 1999,
                    "price_currency": "USD",
                }
            ]
        )
        game_id = state["games"][0]["game_id"]
        handler = live(library_mod.LibraryHandlers)
        library_mod.LibraryHandlers._api_post_api_v2_library_manual_entry_update(
            handler,
            {
                "game_id": game_id,
                "game": {"name": "Board Game", "platform": "Tabletop"},
            },
        )
        self.assertEqual(handler.status, 200)
        stored = openbox.load_state_readonly()["games"][0]
        self.assertNotIn("price_paid_cents", stored)
        self.assertNotIn("price_currency", stored)

    def test_trash_drops_the_continue_shelf_pin(self):
        state = seed_state(
            games=[{"name": "Doom", "path": "/games/doom.wad"}],
            games_extra=[],
        )
        game_id = state["games"][0]["game_id"]
        openbox.save_state(
            {
                **state,
                "ui_state": {
                    "continue_shelf": {
                        "revision": 3,
                        "pins": [{"game_id": game_id}, {"game_id": "game-gone"}],
                    }
                },
            }
        )
        handler = live(library_mod.LibraryHandlers)
        library_mod.LibraryHandlers._api_post_api_v2_library_trash(
            handler, {"game_id": game_id}
        )
        self.assertEqual(handler.status, 200)
        shelf = openbox.load_state_readonly()["ui_state"]["continue_shelf"]
        self.assertEqual([pin["game_id"] for pin in shelf["pins"]], ["game-gone"])
        self.assertEqual(shelf["revision"], 4)


class PinsHelperTests(unittest.TestCase):
    def test_drop_pins_is_a_noop_without_a_match(self):
        state = {"ui_state": {"continue_shelf": {"revision": 1, "pins": [{"game_id": "a"}]}}}
        self.assertFalse(pins_mod.drop_pins_for_deleted_game(state, "b"))
        self.assertFalse(pins_mod.drop_pins_for_deleted_game(state, ""))
        self.assertEqual(state["ui_state"]["continue_shelf"]["revision"], 1)

    def test_drop_pins_tolerates_missing_shelf(self):
        self.assertFalse(pins_mod.drop_pins_for_deleted_game({}, "a"))
        self.assertFalse(pins_mod.drop_pins_for_deleted_game({"ui_state": None}, "a"))


# ── RH-17 / RH-18: settings guards ────────────────────────────────────────────


class SettingsGuardTests(unittest.TestCase):
    def test_safe_float_rejects_non_finite_values(self):
        for value in ("inf", "-inf", "NaN", float("inf")):
            with self.assertRaises(ValueError):
                settings_mod._safe_float(value, 0.0, "bad float")

    def test_safe_float_and_int_reject_containers(self):
        with self.assertRaises(ValueError):
            settings_mod._safe_float([], 0.0, "bad float")
        with self.assertRaises(ValueError):
            settings_mod._safe_int({}, 0, "bad int")
        with self.assertRaises(ValueError):
            settings_mod._safe_int(True, 0, "bad int")

    def test_safe_numbers_still_accept_scalars_and_none(self):
        self.assertEqual(settings_mod._safe_int(None, 7, "bad"), 7)
        self.assertEqual(settings_mod._safe_int("12", 0, "bad"), 12)
        self.assertEqual(settings_mod._safe_float("1.5", 0.0, "bad"), 1.5)

    def test_perf_profiles_reject_non_finite_tdp(self):
        for bad in ("inf", "-inf", "NaN"):
            handler = live(settings_mod.SettingsHandlers)
            with self.assertRaises(ValueError):
                settings_mod.SettingsHandlers.save_perf_profiles(
                    handler, {"perf_profiles": {"deck": {"tdp_w": bad}}}
                )

    def test_perf_profiles_store_finite_values(self):
        seed_state()
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_perf_profiles(
            handler, {"perf_profiles": {"deck": {"tdp_w": 8, "restore_tdp_w": 4}}}
        )
        self.assertEqual(handler.status, 200)
        stored = openbox.load_state_readonly()["perf_profiles"]["deck"]
        self.assertEqual(stored["tdp_w"], 8.0)
        # The persisted file must still be strict JSON (no Infinity/NaN literals).
        raw = (Path(_DATA_DIR) / "library.json").read_text(encoding="utf-8")
        self.assertNotIn("Infinity", raw)
        self.assertNotIn("NaN", raw)

    def test_settings_save_cannot_overwrite_the_kiosk_pin_hash(self):
        seed_state(settings={"museum_kiosk_pin_hash": "pbkdf2$keep-me"})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(
            handler, {"museum_kiosk_pin_hash": "attacker", "currency": "EUR"}
        )
        self.assertEqual(handler.status, 200)
        stored = openbox.load_state_readonly()["settings"]
        self.assertEqual(stored["museum_kiosk_pin_hash"], "pbkdf2$keep-me")
        self.assertEqual(stored["currency"], "EUR")

    def test_settings_save_republishes_native_host_flags(self):
        seed_state(settings={"tray_enabled": False, "minimize_to_tray": False})
        handler = live(settings_mod.SettingsHandlers)
        settings_mod.SettingsHandlers.save_settings(handler, {"tray_enabled": True})
        self.assertEqual(handler.status, 200)
        flags = (Path(_DATA_DIR) / "native-host-flags").read_text(encoding="utf-8")
        self.assertEqual(flags, "1 0\n")


# ── RH-20: saves/add validates the path ──────────────────────────────────────


class SavePathTests(unittest.TestCase):
    def setUp(self):
        self.state = seed_state(
            games=[{"name": "Doom", "path": "/games/doom.wad"}],
            settings={"save_management_enabled": True},
        )
        self.game_id = self.state["games"][0]["game_id"]

    def _add(self, payload):
        handler = live(data_mod.DataHandlers)
        data_mod.DataHandlers.add_game_save_path(
            handler, {"game_id": self.game_id, **payload}
        )
        return handler

    def test_blank_path_is_rejected(self):
        from api_errors import BadRequest

        with self.assertRaises(BadRequest):
            self._add({"path": "   "})

    def test_relative_path_is_rejected(self):
        from api_errors import BadRequest

        with self.assertRaises(BadRequest):
            self._add({"path": "saves/doom.sav"})

    def test_symlinked_path_is_rejected(self):
        from api_errors import BadRequest

        tmp = Path(tempfile.mkdtemp(prefix="openbox-symlink-"))
        real = tmp / "real"
        real.mkdir()
        link = tmp / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available")
        with self.assertRaises(BadRequest):
            self._add({"path": str(link / "doom.sav")})

    def test_absolute_existing_path_is_stored(self):
        tmp = Path(tempfile.mkdtemp(prefix="openbox-saves-"))
        target = tmp / "doom.sav"
        target.write_text("save", encoding="utf-8")
        handler = self._add({"path": str(target)})
        self.assertEqual(handler.status, 200)
        stored = openbox.load_state_readonly()["games"][0]["save_paths"]
        self.assertEqual(stored, [str(target)])


# ── RH-22 / RH-23: media jobs ────────────────────────────────────────────────


class MediaJobTests(unittest.TestCase):
    def test_bulk_download_restores_the_panel_when_submit_fails(self):
        state = seed_state(
            games=[{"name": "Doom", "launchbox_db_id": "42"}],
        )
        game_id = state["games"][0]["game_id"]
        media_mod.MEDIA_JOB.clear()
        media_mod.MEDIA_JOB.update({"state": "done", "updated": 5})

        def boom(*_args, **_kwargs):
            raise RuntimeError("The background job queue is full.")

        db = Path(tempfile.mkdtemp(prefix="openbox-metadb-")) / "metadata.db"
        db.write_bytes(b"")
        handler = live(media_mod.MediaHandlers)
        try:
            with mock.patch.object(media_mod, "METADATA_DATABASE", db):
                with mock.patch.object(media_mod.JOB_MANAGER, "submit", side_effect=boom):
                    with mock.patch.object(
                        media_mod, "start_media_queue_worker", lambda *a, **k: None
                    ):
                        with self.assertRaises(Exception) as ctx:
                            media_mod.MediaHandlers.bulk_media(
                                handler,
                                {
                                    "media": ["cover"],
                                    "game_ids": [game_id],
                                    "platform": "all",
                                },
                            )
            self.assertIn("queue is full", str(ctx.exception))
            self.assertEqual(media_mod.MEDIA_JOB.get("state"), "error")
            self.assertIn("queue is full", media_mod.MEDIA_JOB.get("errors")[0])
        finally:
            media_mod.MEDIA_JOB.clear()

    def test_changed_game_fields_ignores_untouched_keys(self):
        game = {"game_id": "g1", "favorite": False, "name": "Doom"}
        target = {"game_id": "g1", "favorite": True, "name": "Doom", "cover": "/c.png"}
        changed = media_mod._changed_game_fields(target, game)
        self.assertEqual(changed, {"favorite": True, "cover": "/c.png"})


# ── RH-24: theme selection ───────────────────────────────────────────────────


class ThemeSelectTests(unittest.TestCase):
    def setUp(self):
        seed_state()
        self.themes = Path(_DATA_DIR) / "themes"
        self.themes.mkdir(parents=True, exist_ok=True)
        (self.themes / "nord.css").write_text(":root{}", encoding="utf-8")

    def test_separator_and_extension_forms_are_rejected(self):
        from api_errors import NotFound

        for name in ("../nord", "sub/nord", "nord.css", "..\\nord"):
            handler = live(extensions_mod.ExtensionsHandlers)
            with self.assertRaises((NotFound, FileNotFoundError)):
                extensions_mod.ExtensionsHandlers.select_theme(handler, {"name": name})
        # Nothing was persisted by the rejected attempts.
        self.assertNotIn("theme", openbox.load_state_readonly()["settings"])

    def test_plain_theme_name_is_stored(self):
        handler = live(extensions_mod.ExtensionsHandlers)
        extensions_mod.ExtensionsHandlers.select_theme(handler, {"name": "nord"})
        self.assertEqual(handler.status, 200)
        self.assertEqual(openbox.load_state_readonly()["settings"]["theme"], "nord")


# ── RH-25: extra launching ──────────────────────────────────────────────────


class ExtraLaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="openbox-extra-"))
        self.doc = self.tmp / "manual.pdf"
        self.doc.write_text("pdf", encoding="utf-8")
        state = seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "documents": [{"name": "Manual", "path": str(self.doc)}],
                    "applications": [{"name": "App", "path": str(self.doc), "command": ""}],
                }
            ]
        )
        self.game_id = state["games"][0]["game_id"]

    def test_negative_index_is_rejected(self):
        from api_errors import BadRequest

        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(BadRequest):
            sessions_mod.SessionHandlers.launch_extra(
                handler,
                {"game_id": self.game_id, "kind": "applications", "index": -1},
            )

    def test_missing_index_is_rejected(self):
        from api_errors import BadRequest

        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(BadRequest):
            sessions_mod.SessionHandlers.launch_extra(
                handler, {"game_id": self.game_id, "kind": "applications"}
            )

    def test_relative_extra_path_is_rejected(self):
        from api_errors import BadRequest

        state = seed_state(
            games=[
                {
                    "name": "Doom",
                    "path": "/games/doom.wad",
                    "applications": [{"name": "App", "path": "relative/app", "command": ""}],
                }
            ]
        )
        game_id = state["games"][0]["game_id"]
        handler = live(sessions_mod.SessionHandlers)
        with self.assertRaises(BadRequest):
            sessions_mod.SessionHandlers.launch_extra(
                handler, {"game_id": game_id, "kind": "applications", "index": 0}
            )


# ── RH-28: ScreenScraper ROM paths ──────────────────────────────────────────


class ScreenScraperRomPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="openbox-rom-"))
        self.rom = self.tmp / "game.sfc"
        self.rom.write_text("rom", encoding="utf-8")
        self.other = self.tmp / "secret.txt"
        self.other.write_text("secret", encoding="utf-8")
        self.state = seed_state(
            games=[
                {
                    "name": "SMW",
                    "path": str(self.rom),
                    "platform": "Super Nintendo",
                }
            ]
        )

    def test_library_rom_is_accepted(self):
        resolved = screenscraper_mod.validated_rom_path(str(self.rom), self.state)
        self.assertEqual(resolved, self.rom)

    def test_arbitrary_file_is_rejected(self):
        from api_errors import BadRequest

        with self.assertRaises(BadRequest) as ctx:
            screenscraper_mod.validated_rom_path(str(self.other), self.state)
        self.assertEqual(ctx.exception.code, "SCREENSCRAPER_ROM_PATH_INVALID")

    def test_relative_and_missing_paths_are_rejected(self):
        from api_errors import BadRequest

        with self.assertRaises(BadRequest):
            screenscraper_mod.validated_rom_path("game.sfc", self.state)
        with self.assertRaises(BadRequest):
            screenscraper_mod.validated_rom_path(str(self.tmp / "nope.sfc"), self.state)
        stray = self.tmp / "saved.bin"
        stray.write_text("keep", encoding="utf-8")
        with self.assertRaises(BadRequest):
            screenscraper_mod.validated_rom_path(str(stray), self.state)

    def test_empty_path_is_no_rom(self):
        self.assertIsNone(screenscraper_mod.validated_rom_path("", self.state))
        self.assertIsNone(screenscraper_mod.validated_rom_path(None, self.state))


if __name__ == "__main__":
    unittest.main(verbosity=2)
