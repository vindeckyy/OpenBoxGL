#!/usr/bin/env python3
"""Bulk literal find/replace stays scoped to selected games and one field."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import pkg.parity  # noqa: E402,F401
from pkg.parity.parity_bulk_edit import find_replace  # noqa: E402


def games():
    return [
        {"game_id": "g1", "name": "Super Mario", "genre": "Platformer"},
        {"game_id": "g2", "name": "Mario Kart", "genre": "Racing"},
        {"game_id": "g3", "name": "Zelda", "genre": "Adventure"},
    ]


class BulkEditTests(unittest.TestCase):
    def test_dry_run_reports_matches_without_writing(self):
        value = games()
        result = find_replace(value, ["g1", "g2"], "name", "Mario", "Mario Bros")
        self.assertEqual(result["matched"], 2)
        self.assertFalse(result["applied"])
        self.assertEqual(value[0]["name"], "Super Mario")

    def test_apply_scopes_to_selection_and_field(self):
        value = games()
        result = find_replace(value, ["g2"], "name", "Mario", "Mario Bros", dry_run=False)
        self.assertTrue(result["applied"])
        self.assertEqual(value[0]["name"], "Super Mario")
        self.assertEqual(value[1]["name"], "Mario Bros Kart")
        self.assertEqual(value[1]["genre"], "Racing")

    def test_unknown_field_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "field"):
            find_replace(games(), ["g1"], "path", "/", "x")
        for field in ("game_id", "favorite", "__proto__", "exec", ""):
            with self.assertRaises(ValueError):
                find_replace(games(), ["g1"], field, "a", "b")

    def test_numeric_index_selection_edits_the_selected_games(self):
        value = games()
        # The library UI sends projected array positions, not game_ids.
        result = find_replace(value, [0, 1], "name", "Mario", "Luigi", dry_run=False)
        self.assertEqual(result["matched"], 2)
        self.assertEqual([item["game_id"] for item in result["games"]], ["g1", "g2"])
        self.assertEqual(value[0]["name"], "Super Luigi")
        self.assertEqual(value[1]["name"], "Luigi Kart")
        self.assertEqual(value[2]["name"], "Zelda")

    def test_index_zero_selects_the_first_game(self):
        value = games()
        result = find_replace(value, [0], "name", "Super", "Mega", dry_run=False)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(value[0]["name"], "Mega Mario")
        self.assertEqual(value[1]["name"], "Mario Kart")

    def test_game_id_selection_edits_the_same_game_as_its_index(self):
        by_id = games()
        by_index = games()
        from_id = find_replace(by_id, ["g2"], "name", "Kart", "Karts", dry_run=False)
        from_index = find_replace(by_index, [1], "name", "Kart", "Karts", dry_run=False)
        self.assertEqual(from_id["games"], from_index["games"])
        self.assertEqual(by_id, by_index)

    def test_numeric_zero_replacement_is_kept(self):
        value = games()
        result = find_replace(value, [0], "name", "Mario", 0, dry_run=False)
        self.assertEqual(result["games"][0]["after"], "Super 0")
        self.assertEqual(value[0]["name"], "Super 0")
        self.assertEqual(find_replace(games(), ["g1"], "name", "Mario", "0")["games"][0]["after"], "Super 0")

    def test_selection_must_be_a_list_of_ids(self):
        for ids in ("abc", 42, {"g1": True}, None, [""]):
            with self.assertRaises(ValueError):
                find_replace(games(), ids, "name", "Mario", "x")

    def test_stale_selection_matches_nothing(self):
        self.assertEqual(find_replace(games(), [99], "name", "Mario", "x")["matched"], 0)
        self.assertEqual(find_replace(games(), ["gone"], "name", "Mario", "x")["matched"], 0)

    def test_stable_id_wins_over_a_lookalike_index(self):
        value = [
            {"game_id": "g1", "name": "Alpha Game"},
            {"game_id": "0", "name": "Zero Game"},
        ]
        result = find_replace(value, [0], "name", "Game", "Entry", dry_run=False)
        self.assertEqual([item["game_id"] for item in result["games"]], ["0"])
        self.assertEqual(value[0]["name"], "Alpha Game")
        self.assertEqual(value[1]["name"], "Zero Entry")

    def test_replacement_cannot_blank_a_name_or_break_progress(self):
        with self.assertRaisesRegex(ValueError, "Name is required"):
            find_replace(games(), ["g3"], "name", "Zelda", "")
        progress = [{"game_id": "g1", "name": "Game", "progress": "Playing"}]
        with self.assertRaisesRegex(ValueError, "progress"):
            find_replace(progress, [0], "progress", "ing", "")
        ok = find_replace(progress, [0], "progress", "Playing", "Beaten", dry_run=False)
        self.assertEqual(ok["games"][0]["after"], "Beaten")
        self.assertEqual(progress[0]["progress"], "Beaten")

    def test_replacement_cannot_expand_a_field_without_limit(self):
        value = [{"game_id": "g1", "name": "a" * 400}]
        with self.assertRaisesRegex(ValueError, "too long"):
            find_replace(value, [0], "name", "a", "b" * 500)
        self.assertEqual(value[0]["name"], "a" * 400)

    def test_string_selection_is_rejected_not_iterated(self):
        # "12" must never be read as games 1 and 2.
        for bad in ("12", b"12", 12):
            with self.assertRaisesRegex(ValueError, "list of ids"):
                find_replace(games(), bad, "name", "Mario", "Luigi", dry_run=False)

    def test_empty_selection_and_find_are_rejected(self):
        with self.assertRaises(ValueError):
            find_replace(games(), [], "name", "Mario", "x")
        with self.assertRaises(ValueError):
            find_replace(games(), ["g1"], "name", "", "x")

    def test_preview_is_bounded(self):
        value = [{"game_id": f"g{index}", "name": "Mario"} for index in range(150)]
        result = find_replace(value, [item["game_id"] for item in value], "name", "Mario", "Luigi")
        self.assertEqual(len(result["games"]), 100)
        self.assertEqual(result["truncated"], 50)


if __name__ == "__main__":
    unittest.main()
