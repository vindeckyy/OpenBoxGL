"""ES-DE gamelist parser and stale-safe import-plan contracts."""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_esde_import import (  # noqa: E402
    ESDEImportError,
    StaleESDEPlan,
    _map_path,
    apply_import_plan,
    build_import_plan,
    parse_gamelist,
)


XML = """<?xml version="1.0"?><gameList>
<game><path>./roms/quake.zip</path><name>Quake</name><system>pc</system>
<image>./media/quake.png</image><marquee>./media/quake-marquee.png</marquee>
<releasedate>19960522T000000</releasedate><rating>0.8</rating><favorite>true</favorite><id>q1</id></game>
<game><path>./roms/doom.zip</path><name>Doom</name><genre>FPS</genre></game>
</gameList>"""


class ESDEImportTests(unittest.TestCase):
    def test_parse_normalizes_metadata_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "gamelist.xml"
            source.write_text(XML, encoding="utf-8")
            parsed = parse_gamelist(source)
        self.assertEqual(len(parsed["games"]), 2)
        first = parsed["games"][0]
        self.assertEqual(first["name"], "Quake")
        self.assertEqual(first["year"], "1996")
        self.assertEqual(first["rating"], 4.0)
        self.assertTrue(first["favorite"])
        self.assertEqual(Path(first["path"]).parts[-2:], Path("roms/quake.zip").parts)
        self.assertEqual(Path(first["cover"]).parts[-2:], Path("media/quake.png").parts)
        self.assertEqual(first["source_identity"], "esde:q1")

    def test_map_path_keeps_the_original_case_of_a_windows_suffix(self):
        # RH-145: the suffix was sliced from the case-folded key, so
        # `D:/Roms/SNES/Chrono Trigger.sfc` became `/games/snes/chrono trigger.sfc`
        # and no case-sensitive filesystem had it.
        options = {"path_mappings": {"D:/Roms": "/games"}}
        self.assertEqual(
            _map_path("D:/Roms/SNES/Chrono Trigger.sfc", options),
            "/games/SNES/Chrono Trigger.sfc",
        )
        # Case-insensitive matching still applies to the comparison.
        self.assertEqual(
            _map_path("d:/roms/SNES/Chrono Trigger.sfc", options),
            "/games/SNES/Chrono Trigger.sfc",
        )

    def test_parse_rejects_bad_root_and_giant_input(self):
        with self.assertRaises(ESDEImportError):
            parse_gamelist("<launchbox/>")
        with self.assertRaises(ESDEImportError):
            parse_gamelist(XML, max_xml_bytes=8)

    def test_plan_adds_and_merges_by_source_identity(self):
        existing = {"games": [{"game_id": "openbox-q", "name": "Old Quake", "source_identity": "esde:q1", "path": "/old/quake.zip"}], "settings": {}}
        plan = build_import_plan({"games": parse_gamelist(XML)["games"], "source_digest": "source"}, existing)
        self.assertEqual(plan["counts"]["added"], 1)
        self.assertEqual(plan["counts"]["merged"], 1)
        self.assertIn("name", plan["operations"][0]["review_fields"])

    def test_apply_requires_matching_plan_and_preserves_input(self):
        source = parse_gamelist(XML)
        state = {"games": [], "settings": {}}
        plan = build_import_plan(source, state)
        before = copy.deepcopy(state)
        result = apply_import_plan(plan, state, preview_token=plan["preview_token"])
        self.assertEqual(len(result["games"]), 2)
        self.assertEqual(state, before)
        with self.assertRaises(StaleESDEPlan):
            apply_import_plan(plan, {"games": [{"game_id": "changed"}], "settings": {}})

    def test_apply_recomputes_against_source(self):
        state = {"games": [], "settings": {}}
        source = parse_gamelist(XML)
        plan = build_import_plan(source, state)
        changed = dict(source)
        changed["games"] = source["games"][:1]
        with self.assertRaises(StaleESDEPlan):
            apply_import_plan(plan, state, source=changed)

    def test_exclusions_duplicates_merge_and_compact_validation(self):
        from pkg.parity.parity_esde_import import _find_target, apply_compact_import_plan

        xml = """<?xml version="1.0"?><gameList>
        <game><path>./roms/quake.zip</path><name>Quake</name><genre>Shooter</genre><id>q1</id></game>
        <game><path>./roms/quake.zip</path><name>Quake Dup</name><id>q1</id></game>
        <game><path>./roms/doom.zip</path><name>Doom</name><id>d1</id></game>
        <game><path>./roms/hexen.zip</path><name>Hexen</name><id>h1</id></game>
        </gameList>"""
        source = parse_gamelist(xml)
        existing = {
            "games": [{"game_id": "g-q", "name": "Old Quake", "source_identity": "esde:q1", "path": "/roms/quake.zip"}],
            "settings": {},
        }
        opts = {
            "import_exclusions": [
                ("esde", "d1"),
                {"source": "es-de", "external_id": "esde:h1"},
            ],
        }
        plan = build_import_plan(source, existing, options=opts)
        self.assertEqual(plan["counts"]["merged"], 1)
        self.assertEqual(plan["counts"]["duplicates"], 1)
        self.assertEqual(plan["counts"]["skipped"], 1)
        self.assertEqual(plan["counts"]["excluded"], 2)
        applied = apply_compact_import_plan(
            source,
            existing,
            preview_token=plan["preview_token"],
            source_digest=plan["source_digest"],
            state_revision=plan["state_revision"],
            options=opts,
        )
        self.assertEqual(applied["import_counts"]["merged"], 1)
        self.assertEqual(applied["import_counts"]["skipped"], 1)
        self.assertEqual(applied["import_counts"]["excluded"], 2)
        self.assertEqual(applied["games"][0]["genre"], "Shooter")

        # _find_target fallback branches (source_identity, missing target_game_id, target_index, none)
        games_list = [{"name": "A", "source_identity": "esde:a"}, {"name": "B"}]
        self.assertIs(_find_target(games_list, {"source_id": "esde:a"}), games_list[0])
        self.assertIsNone(_find_target(games_list, {"target_game_id": "missing"}))
        self.assertIs(_find_target(games_list, {"target_index": 1}), games_list[1])
        self.assertIsNone(_find_target(games_list, {"target_index": 99}))

        # apply_compact_import_plan error and stale branches
        with self.assertRaises(ValueError):
            apply_compact_import_plan(source, existing, preview_token="", source_digest=plan["source_digest"])
        with self.assertRaises(ValueError):
            apply_compact_import_plan(source, existing, preview_token=plan["preview_token"], source_digest="")
        with self.assertRaises(StaleESDEPlan):
            apply_compact_import_plan(source, existing, preview_token=plan["preview_token"], source_digest="0" * 64)
        with self.assertRaises(StaleESDEPlan):
            apply_compact_import_plan(
                source,
                existing,
                preview_token=plan["preview_token"],
                source_digest=plan["source_digest"],
                state_revision="0" * 64,
            )
        with self.assertRaises(StaleESDEPlan):
            apply_compact_import_plan(
                source,
                existing,
                preview_token="0" * 64,
                source_digest=plan["source_digest"],
                state_revision=plan["state_revision"],
                options=opts,
            )


if __name__ == "__main__":
    unittest.main()
