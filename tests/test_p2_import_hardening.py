#!/usr/bin/env python3
"""Regression tests for the PP-151..PP-170 Python parity fixes.

Each test names the finding it pins down, so a future change that reintroduces
the bug fails with the audit id in the output.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "pkg" / "parity"))

from pkg.parity import parity_discovery  # noqa: E402
from pkg.parity import parity_emulator_defs  # noqa: E402
from pkg.parity import parity_esde_import as esde  # noqa: E402
from pkg.parity import parity_integrations  # noqa: E402
from pkg.parity import parity_launchbox_import as launchbox  # noqa: E402
from pkg.parity import parity_screenscraper as screenscraper  # noqa: E402
from pkg.parity import parity_setup_preview as preview  # noqa: E402
from pkg.parity.parity_gameyfin import GameyfinError, _download_filename, gameyfin_settings, normalize_base_url  # noqa: E402
import pkg.parity.parity_import as parity_import  # noqa: E402
from pkg.parity.parity_import import (  # noqa: E402
    detect_dependencies,
    import_multi_platform,
    import_rpcs3_hdd,
    import_scummvm,
    parse_cue,
    parse_m3u,
)
from pkg.parity.parity_storefront import _json_payload, catalog_steam  # noqa: E402
from pkg.parity.parity_storefront_windows import _gog_task, _relative, _task_path  # noqa: E402


def _write_sfo(path: Path, title: str) -> None:
    key = b"TITLE\x00"
    value = title.encode() + b"\x00"
    key_table = 20 + 16
    data_table = key_table + len(key)
    header = b"\x00PSF" + struct.pack("<I", 0x101) + struct.pack("<III", key_table, data_table, 1)
    entry = struct.pack("<HHIII", 0, 0x0204, len(value), len(value), 0)
    path.write_bytes(header + entry + key + value)


class Rpcs3ImporterTests(unittest.TestCase):
    """PP-151: JB dumps, `- path:` without PyYAML, and macOS config folders."""

    def test_jb_disc_folder_keeps_its_dump_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump = root / "My Blu-ray Game"
            (dump / "PS3_GAME").mkdir(parents=True)
            _write_sfo(dump / "PS3_GAME" / "PARAM.SFO", "Blu-ray Title")
            (dump / "PS3_DISC.SFB").write_text("x", encoding="utf-8")
            config = root / ".config/rpcs3"
            config.mkdir(parents=True)
            (config / "games.yml").write_text(f"{dump}:\n  title: Blu-ray\n", encoding="utf-8")
            errors: list[str] = []
            games = import_rpcs3_hdd(root, errors=errors)
            self.assertEqual([game["name"] for game in games], ["Blu-ray Title"])
            self.assertEqual(Path(games[0]["path"]), dump)
            self.assertEqual(errors, [])

    def test_jb_dump_title_falls_back_to_the_dump_folder_not_ps3_game(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump = root / "My Dump"
            (dump / "PS3_GAME").mkdir(parents=True)
            # A PARAM.SFO with no readable TITLE: the fallback must be the dump.
            (dump / "PS3_GAME" / "PARAM.SFO").write_bytes(b"\x00PSF" + b"\x00" * 30)
            config = root / ".config/rpcs3"
            config.mkdir(parents=True)
            (config / "games.yml").write_text(f"{dump}: {{}}\n", encoding="utf-8")
            games = import_rpcs3_hdd(root)
            self.assertEqual([game["name"] for game in games], ["My Dump"])

    def test_config_yml_list_item_without_pyyaml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            game = root / "External Game"
            game.mkdir()
            _write_sfo(game / "PARAM.SFO", "External Title")
            config = root / ".config/rpcs3"
            config.mkdir(parents=True)
            (config / "config.yml").write_text(
                f"games:\n  - path: {game}\n", encoding="utf-8"
            )
            with mock.patch.object(parity_emulator_defs, "yaml", None):
                games = import_rpcs3_hdd(root)
            self.assertEqual([title["name"] for title in games], ["External Title"])

    def test_macos_library_config_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / "Library" / "Application Support" / "rpcs3"
            library.mkdir(parents=True)
            game = root / "Mac Game"
            game.mkdir()
            _write_sfo(game / "PARAM.SFO", "Mac Title")
            (library / "games.yml").write_text(f"{game}: {{}}\n", encoding="utf-8")
            games = import_rpcs3_hdd(root)
            self.assertEqual([title["name"] for title in games], ["Mac Title"])

    def test_custom_path_scans_a_dump_root(self):
        """PP-163: the Setup Center's custom folder is honoured."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dump = root / "Game One"
            (dump / "PS3_GAME").mkdir(parents=True)
            _write_sfo(dump / "PS3_GAME" / "PARAM.SFO", "Game One")
            games = import_rpcs3_hdd(root / "unused-home", path=str(root))
            self.assertEqual([title["name"] for title in games], ["Game One"])


class BiosHintTests(unittest.TestCase):
    """PP-152: hints are rebased on components, never by string replacement."""

    def test_root_home_does_not_corrupt_hint_paths(self):
        # `Path.home() == "/"` made the old `str(path).replace("/", home)` rewrite
        # every separator: `/opt/bios` became `/tmp/xyzopt/tmp/xyzbios`.
        hints = {"TestEmu": [("hint", Path("/opt/bios"))]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(parity_import.BIOS_HINTS, hints), mock.patch.object(
                parity_import, "_BIOS_HINTS_HOME", Path("/")
            ):
                result = detect_dependencies("TestEmu", home=root)
        self.assertEqual(result["required"][0]["path"], str(root / "opt" / "bios"))


class SheetReferenceTests(unittest.TestCase):
    """PP-153: absolute and Windows-spelled sheet references resolve."""

    def test_absolute_and_backslash_references_resolve(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            disc_one = root / "sub" / "Game (Disc 1).chd"
            disc_one.parent.mkdir(parents=True)
            disc_one.write_text("x", encoding="utf-8")
            disc_two = root / "sub" / "Game (Disc 2).chd"
            disc_two.write_text("x", encoding="utf-8")
            playlist = root / "game.m3u"
            playlist.write_text(f"{disc_one}\nsub\\Game (Disc 2).chd\n", encoding="utf-8")
            self.assertEqual(parse_m3u(playlist), [disc_one.resolve(), disc_two.resolve()])
            cue = root / "sub" / "Game.cue"
            cue.write_text('FILE "Game (Disc 1).chd" BINARY\n', encoding="utf-8")
            self.assertEqual(parse_cue(cue), [disc_one.resolve()])
            imported = import_multi_platform(
                root,
                {".chd", ".m3u", ".cue"},
                {".chd": "Disc image", ".m3u": "Disc image", ".cue": "Disc image"},
                write_m3u=False,
            )
            # The two discs are named by the sheet, so only the sheet is a row.
            self.assertEqual([Path(item["path"]).name for item in imported], ["Game.cue"])


class ScummvmPathTests(unittest.TestCase):
    """PP-163: a custom ScummVM folder is read before the default locations."""

    def test_custom_folder_ini_is_used(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            custom = root / "portable"
            custom.mkdir()
            (custom / "scummvm.ini").write_text(
                "[monkey]\ndescription=Monkey Island\npath=/games/monkey\n", encoding="utf-8"
            )
            games = import_scummvm(root / "empty-home", path=str(custom))
            self.assertEqual([game["name"] for game in games], ["Monkey Island"])


class EsdeImportPlanTests(unittest.TestCase):
    """PP-154/155/156/158."""

    XML = (
        "<?xml version='1.0'?><gameList>"
        "<game><path>./roms/quake.zip</path><name>Quake</name><rating>0.8</rating>"
        "<favorite>false</favorite><id>q1</id></game>"
        "</gameList>"
    )

    def _existing(self, **extra):
        # A bytes source has no parent folder, so the gamelist path stays relative;
        # the existing row uses the same relative spelling so `_path_key` matches.
        game = {"game_id": "g1", "name": "Quake", "path": "roms/quake.zip", "favorite": True}
        game.update(extra)
        return {"games": [game], "settings": {}}

    def test_merge_persists_the_esde_identity(self):
        existing = self._existing(source_identities=["steam:2200"], source_identity="steam:2200")
        plan = esde.build_import_plan(self.XML.encode(), existing)
        changes = next(op["changes"] for op in plan["operations"] if op["action"] == "merge")
        self.assertEqual(changes["esde_source_id"], "q1")
        self.assertEqual(changes["source_identities"], ["esde:q1", "steam:2200"])
        # The primary identity belongs to the store the game came from.
        self.assertNotIn("source_identity", changes)

    def test_explicit_false_flag_clears_when_overwritable(self):
        plan = esde.build_import_plan(
            self.XML.encode(), self._existing(), options={"overwrite_fields": ["favorite"]}
        )
        merge = next(op for op in plan["operations"] if op["action"] == "merge")
        self.assertIs(merge["changes"]["favorite"], False)

    def test_relative_paths_resolve_against_the_gamelist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gamelist = root / "gamelist.xml"
            gamelist.write_text(
                "<gameList><game><path>../roms/quake.zip</path><name>Quake</name>"
                "<image>media/quake.png</image></game></gameList>",
                encoding="utf-8",
            )
            parsed = esde.parse_gamelist(gamelist)
            game = parsed["games"][0]
            self.assertEqual(Path(game["path"]), (root / "../roms/quake.zip").resolve())
            self.assertEqual(Path(game["cover"]), (root / "media/quake.png").resolve())

    def test_non_finite_and_negative_ratings_are_dropped(self):
        xml = (
            "<gameList><game><path>/a</path><name>A</name><rating>nan</rating></game>"
            "<game><path>/b</path><name>B</name><rating>-0.5</rating></game>"
            "<game><path>/c</path><name>C</name><rating>0.8</rating></game></gameList>"
        )
        games = esde.parse_gamelist(xml.encode())["games"]
        ratings = [game.get("rating") for game in games]
        self.assertEqual(ratings, [None, None, 4.0])
        json.dumps(games, allow_nan=False)

    def test_bom_prefixed_xml_string_is_not_a_path(self):
        parsed = esde.parse_gamelist("\ufeff<gameList><game><path>/a</path><name>A</name></game></gameList>")
        self.assertEqual([game["name"] for game in parsed["games"]], ["A"])

    def test_find_target_prefers_the_targeted_game(self):
        games = [
            {"game_id": "other", "source_identity": "esde:q1"},
            {"game_id": "chosen", "source_identity": "esde:zzz"},
        ]
        found = esde._find_target(
            games, {"target_game_id": "chosen", "source_id": "esde:q1"}
        )
        self.assertEqual(found["game_id"], "chosen")

    def test_replayed_plan_rejects_changed_exclusions(self):
        existing = self._existing()
        plan = esde.build_import_plan(self.XML.encode(), existing)
        stale = {
            "games": existing["games"],
            "settings": {"import_exclusions": [{"source": "esde", "external_id": "q1"}]},
        }
        with self.assertRaises(esde.StaleESDEPlan):
            esde.apply_import_plan(plan, stale)


class LaunchboxMergeTests(unittest.TestCase):
    """PP-157: identity union and `overwrite_fields=True` for emulator fields."""

    def test_identity_union_and_emulator_overwrite(self):
        imported = {
            "launchbox_source_id": "77",
            "source_identity": "launchbox:77",
            "source_identities": ["launchbox:77"],
            "name": "Quake",
            "emulator_id": "retroarch",
            "emulator_adapter_id": "retroarch-snes",
        }
        existing = {
            "game_id": "g1",
            "name": "Quake",
            "source_identity": "steam:2200",
            "source_identities": ["path:/roms/quake.zip", "steam:2200"],
            "emulator_id": "other",
        }
        changes, _review = launchbox._changes(existing, imported, {"overwrite_fields": True})
        self.assertEqual(
            changes["source_identities"],
            ["launchbox:77", "path:/roms/quake.zip", "steam:2200"],
        )
        self.assertEqual(changes["emulator_id"], "retroarch")
        self.assertEqual(changes["emulator_adapter_id"], "retroarch-snes")
        self.assertNotIn("source_identity", changes)


class GameyfinHardeningTests(unittest.TestCase):
    """PP-159."""

    def test_content_disposition_traversal_is_rejected(self):
        self.assertEqual(_download_filename('attachment; filename=".."', "7"), "gameyfin-7.bin")
        self.assertEqual(_download_filename('attachment; filename="%2e%2e"', "7"), "gameyfin-7.bin")
        self.assertEqual(_download_filename("attachment", "7"), "gameyfin-7.bin")
        self.assertEqual(
            _download_filename("attachment; filename=\"ignored.bin\"; filename*=UTF-8''real%20name.zip", "7"),
            "real name.zip",
        )

    def test_base_url_rejects_query_and_fragment(self):
        for value in ("https://gameyfin.example/api?x=1", "https://gameyfin.example/api#frag"):
            with self.assertRaises(GameyfinError):
                normalize_base_url(value)

    def test_auto_import_setting_tolerates_any_shape(self):
        self.assertFalse(gameyfin_settings({"storefront_auto_import": None})["auto_import"])
        self.assertFalse(gameyfin_settings({"storefront_auto_import": "yes"})["auto_import"])
        self.assertTrue(
            gameyfin_settings({"storefront_auto_import": {"gameyfin": True}})["auto_import"]
        )


class StorefrontTests(unittest.TestCase):
    """PP-160/161."""

    def test_lutris_json_skips_log_prefixes(self):
        payload = _json_payload('[INFO] Starting Lutris\n[{"id": 7, "name": "EA Game"}]')
        self.assertEqual(payload, [{"id": 7, "name": "EA Game"}])

    def test_steam_catalog_ignores_non_numeric_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            root = home / "Steam"
            (root / "steamapps").mkdir(parents=True)
            account = root / "userdata" / "1" / "config"
            account.mkdir(parents=True)
            (account / "localconfig.vdf").write_text(
                '"Apps"\n{\n"99"\n{}\n"not-a-number"\n{}\n}', encoding="utf-8"
            )
            with mock.patch(
                "pkg.parity.parity_storefront.steam_roots", return_value=[root]
            ), mock.patch("pkg.parity.parity_storefront.import_steam", return_value=[]), mock.patch(
                "pkg.parity.parity_storefront.storefront_opener", return_value="/usr/bin/xdg-open"
            ):
                catalog = catalog_steam(home)
            self.assertEqual([entry["id"] for entry in catalog], ["99"])

    def test_gog_task_skips_unusable_primary_task(self):
        with tempfile.TemporaryDirectory() as directory:
            install = Path(directory)
            good = install / "bin" / "game.exe"
            good.parent.mkdir(parents=True)
            good.write_text("x", encoding="utf-8")
            info = {
                "playTasks": [
                    {"isPrimary": True, "type": "URL", "path": "https://example.invalid"},
                    {"path": "\\bin\\game.exe"},
                ]
            }
            exe, _args = _gog_task(install, info)
            self.assertEqual(Path(exe), good)

    def test_task_path_stays_inside_the_install_dir(self):
        install = Path("/games/gog")
        self.assertEqual(_task_path(install, "\\bin\\game.exe"), install / "bin" / "game.exe")
        self.assertEqual(_relative(install, "bin/game.exe"), install / "bin" / "game.exe")


class DiscoveryTests(unittest.TestCase):
    """PP-166: cache signature and negative selection."""

    def tearDown(self):
        parity_discovery.clear_discovery_cache()

    def test_cache_invalidates_on_a_non_sampled_field(self):
        games = [
            {"game_id": str(index), "name": f"Game {index}", "rating": 5, "favorite": False}
            for index in range(5)
        ]
        first = parity_discovery.discovery_lists(games)
        games[2]["hidden"] = True
        second = parity_discovery.discovery_lists(games)
        self.assertNotEqual(first["recently_added"], second["recently_added"])

    def test_negative_selection_is_not_its_own_match(self):
        games = [
            {"name": "A", "genre": "action", "platform": "SNES"},
            {"name": "B", "genre": "action", "platform": "SNES"},
        ]
        related = parity_discovery.related_with_reasons(games, -1)
        self.assertTrue(related)
        self.assertEqual(related[0]["id"], 0)


class ObsAndHighscoreTests(unittest.TestCase):
    """PP-168/169/170."""

    def test_percent_in_basic_ini_does_not_raise(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            profile = home / ".config/obs-studio/basic/profiles/Untitled"
            profile.mkdir(parents=True)
            (profile / "basic.ini").write_text(
                "[Output]\nMode=Simple\n[SimpleOutput]\nFilePath=/tmp/%CCYY-recordings\n",
                encoding="utf-8",
            )
            self.assertEqual(
                parity_integrations.obs_recording_directory(home),
                Path("/tmp/%CCYY-recordings"),
            )

    def test_advanced_mode_uses_the_advanced_recording_path(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            profile = home / ".config/obs-studio/basic/profiles/Untitled"
            profile.mkdir(parents=True)
            (profile / "basic.ini").write_text(
                "[SimpleOutput]\nFilePath=/old\n[Output]\nMode=Advanced\n[AdvOut]\nRecFilePath=/new-clips\n",
                encoding="utf-8",
            )
            self.assertEqual(
                parity_integrations.obs_recording_directory(home), Path("/new-clips")
            )

    def test_flatpak_obs_counts_as_running(self):
        with mock.patch.object(parity_integrations.shutil, "which", return_value=None), mock.patch.object(
            parity_integrations, "_pgrep", return_value=True
        ), mock.patch.object(
            parity_integrations, "obs_recording_directory", return_value=Path("/nonexistent")
        ):
            status = parity_integrations.obs_recording_status()
        self.assertTrue(status["running"])

    def test_highscores_survive_null_path_and_reject_unsafe_rom_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            highscore_dir = root / ".mame" / "hi"
            highscore_dir.mkdir(parents=True)
            (highscore_dir / "sf2.hi").write_text("score", encoding="utf-8")
            (highscore_dir / "sf2-dir").mkdir()
            self.assertEqual(parity_integrations.read_local_highscores({"path": None}, root), [])
            self.assertEqual(parity_integrations.read_local_highscores({"rom_name": "/etc/passwd"}, root), [])
            self.assertEqual(parity_integrations.read_local_highscores({"rom_name": ".."}, root), [])
            scores = parity_integrations.read_local_highscores({"rom_name": "sf2"}, root)
            self.assertEqual([score["file"] for score in scores], ["sf2.hi"])


class ScreenscraperRatingTests(unittest.TestCase):
    """PP-167."""

    def test_grade_converts_to_five_scale(self):
        self.assertEqual(screenscraper._rating({"text": "20"}), 5.0)
        self.assertEqual(screenscraper._rating({"text": "16"}), 4.0)
        self.assertIsNone(screenscraper._rating({"text": "nan"}))


class SetupPreviewDecisionTests(unittest.TestCase):
    """PP-164: counts, cursor validation and non-dict decisions."""

    def test_cursor_rejects_non_object_payload(self):
        import base64

        encoded = base64.urlsafe_b64encode(b"123").decode().rstrip("=")
        with self.assertRaises(preview.PreviewStale):
            preview._decode_cursor(encoded, preview_id="abc", revision=1)

    def test_data_path_treats_a_missing_directory_as_a_directory(self):
        data_dir = Path("/tmp/definitely-missing-openbox-data")
        self.assertEqual(preview._data_path(data_dir), data_dir / "library.json")
        self.assertEqual(preview._data_path(Path("/tmp/library.json")), Path("/tmp/library.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
