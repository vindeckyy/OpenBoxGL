#!/usr/bin/env python3
"""Tests for LaunchBox Premium parity helpers."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from pkg.parity import parity_premium as premium
from pkg.parity.parity_premium import (
    custom_field_defs,
    enhanced_ra_profile,
    import_loose_arcade,
    import_xbox360_folder,
    pick_best_rom,
    rank_rom_group,
    region_score,
    resolve_vita_title,
    rom_quality_score,
)


class PremiumFeatureTests(unittest.TestCase):
    def test_gog_media_rejects_traversal_app_ids(self):
        from pkg.parity.parity_premium import download_gog_media
        with tempfile.TemporaryDirectory() as directory:
            for bad in ("../../escape", "gog_../x", "a/b", "gog_" + "x" * 200):
                with self.assertRaises(ValueError, msg=bad):
                    download_gog_media({"heroic_app_id": bad}, Path(directory))

    def test_custom_field_defs(self):
        defs = custom_field_defs({"custom_field_defs": [{"name": "Cabinet", "options": ["Upright", "Cocktail"]}]})
        self.assertEqual(defs[0]["name"], "Cabinet")
        self.assertEqual(len(defs[0]["options"]), 2)

    def test_rom_ranking_prefers_clean_usa_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bad = root / "Game (Beta).zip"
            good = root / "Game (USA).zip"
            bad.write_bytes(b"x" * 32)
            good.write_bytes(b"y" * 64)
            self.assertEqual(pick_best_rom([str(bad), str(good)]), str(good))
            self.assertEqual(rank_rom_group([str(bad), str(good)])[0], str(good))

    def test_rom_quality_score_missing_path(self):
        # A missing ROM must score worst, not raise.
        missing = Path("/nonexistent/game.zip")
        self.assertGreaterEqual(rom_quality_score(missing), 1000)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            present = root / "Game.zip"
            present.write_bytes(b"x")
            self.assertLess(rom_quality_score(present), rom_quality_score(missing))

    def test_vita_title_resolution(self):
        title = resolve_vita_title({"title": "PCSE01234", "title_id": "PCSE01234", "metadata": {"Title": "Persona 4 Golden"}})
        self.assertEqual(title, "Persona 4 Golden")

    def test_loose_arcade_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "dragon.zip").write_bytes(b"arcade")
            games = import_loose_arcade(root)
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["platform"], "Arcade")

    def test_xbox360_default_xex(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "Halo 3"
            root.mkdir()
            (root / "default.xex").write_bytes(b"xex")
            games = import_xbox360_folder(root.parent)
            self.assertEqual(games[0]["name"], "Halo 3")

    def test_xbox360_games_on_demand_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            god = (
                Path(temporary) / "Halo 3" / "Content" / "0000000000000000"
                / "4D5307E6" / "000D0000" / "00000001"
            )
            god.mkdir(parents=True)
            (god / "default.xex").write_bytes(b"xex")
            games = import_xbox360_folder(Path(temporary), "xenia --launch {path}")
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["platform"], "Xbox 360")
            self.assertEqual(games[0]["source"], "Xbox 360")
            self.assertEqual(games[0]["launch"], "xenia --launch {path}")

    def test_enhanced_ra_profile(self):
        progress = enhanced_ra_profile({"earned": 3, "total": 10, "earned_hardcore": 1}, {"username": "test", "api_key": "key"})
        self.assertIn("commitment_label", progress)


class RegionScoreTests(unittest.TestCase):
    """PP-184: region tokens are parenthesised tags, not arbitrary substrings."""

    def test_title_words_are_not_regions(self):
        # "world" in the title used to score as a World release (best rank), and
        # "us" inside "Darius" as a USA release.
        self.assertEqual(region_score("Super Mario World.sfc"), 5)
        self.assertEqual(region_score("Darius.rom"), 5)
        self.assertEqual(region_score("Super Mario World (Japan).sfc"), 3)
        self.assertEqual(region_score("Darius (Japan).rom"), 3)
        self.assertEqual(region_score("Super Mario World (USA).sfc"), 1)
        self.assertEqual(region_score("Darius (USA).rom"), 1)
        self.assertEqual(region_score("Game (World).zip"), 0)

    def test_usa_release_now_wins_the_tie_break(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            japan = root / "Super Mario World (Japan).sfc"
            usa = root / "Super Mario World (USA).sfc"
            japan.write_bytes(b"j" * 64)
            usa.write_bytes(b"u" * 64)
            self.assertEqual(pick_best_rom([str(japan), str(usa)]), str(usa))


class TrailerParsingTests(unittest.TestCase):
    """PP-184: null Steam payloads and WebM-only trailers."""

    def _call(self, payload, media_root):
        class Response:
            def __init__(self):
                self.body = json.dumps(payload).encode()
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def read(self, size=-1):
                body, self.body = self.body, b""
                return body

        downloaded = {}

        def fake_download(url, destination, opener=None):
            downloaded["url"] = url
            downloaded["destination"] = Path(destination)
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"video")
            return str(destination)

        with mock.patch.object(premium, "provider_urlopen", lambda request, timeout=0: Response()), \
             mock.patch.object(premium, "download_bytes", side_effect=fake_download):
            result = premium.download_steam_trailer({"steam_app_id": "1234"}, media_root)
        return result, downloaded

    def test_null_data_is_reported_not_crashed(self):
        class Response:
            def __init__(self):
                self.body = b'{"1234": {"success": true, "data": null}}'
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def read(self, size=-1):
                body, self.body = self.body, b""
                return body

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(premium, "provider_urlopen", lambda request, timeout=0: Response()):
                with self.assertRaises(ValueError):
                    premium.download_steam_trailer({"steam_app_id": "1234"}, Path(temporary))

    def test_webm_fallback_is_saved_as_webm(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, downloaded = self._call(
                {"1234": {"success": True, "data": {"movies": [
                    {"mp4": None, "webm": {"max": "https://cdn.example/trailer.webm"}},
                ]}}},
                Path(temporary),
            )
            self.assertEqual(downloaded["url"], "https://cdn.example/trailer.webm")
            self.assertEqual(Path(result).name, "trailer.webm")

    def test_mp4_is_preferred_when_present(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, downloaded = self._call(
                {"1234": {"success": True, "data": {"movies": [
                    {"mp4": {"max": "https://cdn.example/trailer.mp4"},
                     "webm": {"max": "https://cdn.example/trailer.webm"}},
                ]}}},
                Path(temporary),
            )
            self.assertEqual(downloaded["url"], "https://cdn.example/trailer.mp4")
            self.assertEqual(Path(result).name, "trailer.mp4")

    def test_non_ascii_app_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                premium.download_steam_trailer({"steam_app_id": "\u00b2"}, Path(temporary))

    def test_a_null_active_media_pack_list_is_coerced(self):
        """PP-253: `"active_media_packs": null` raised TypeError."""
        state = {"settings": {"active_media_packs": None}}
        pack = premium.apply_media_pack(state, "badges-core")
        self.assertEqual(pack["id"], "badges-core")
        self.assertEqual(state["settings"]["active_media_packs"], ["badges-core"])
        listed = {item["id"]: item["active"] for item in premium.list_media_packs(state["settings"])}
        self.assertTrue(listed["badges-core"])

    def test_a_non_list_active_media_pack_value_is_coerced(self):
        """PP-253: a string or object value must not raise either."""
        listed = premium.list_media_packs({"active_media_packs": "badges-core"})
        self.assertTrue(next(item for item in listed if item["id"] == "badges-core")["active"])
        listed = premium.list_media_packs({"active_media_packs": {"badges-core": True}})
        self.assertFalse(any(item["active"] for item in listed))
        state = {"settings": {"active_media_packs": {"badges-core": True}}}
        premium.apply_media_pack(state, "badges-core")
        self.assertEqual(state["settings"]["active_media_packs"], ["badges-core"])


if __name__ == "__main__":
    unittest.main()
