#!/usr/bin/env python3
"""P5: duplicate detection and merge tests.

Detection groups identity/path/title collisions; merge keeps the record with
history and sends the duplicates to the trash bin so the operation is
reversible through the existing undo/restore path.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_duplicates import (  # noqa: E402
    KIND_IDENTITY,
    KIND_PATH,
    KIND_TITLE,
    apply_merge,
    find_duplicates,
    merge_plan,
    normalize_path,
    normalize_title,
)


class TruncationAndShapeTests(unittest.TestCase):
    """PP-147/PP-148: `truncated` counts group sizes, and the merge survives
    non-object records plus `None` playlists/trash."""

    def _unique_library(self, count):
        return {
            "games": [
                {"game_id": f"g{index}", "name": f"Game {index}", "platform": "PC", "path": f"/roms/g{index}"}
                for index in range(count)
            ],
            "playlists": [],
            "trash": [],
        }

    def test_a_large_duplicate_free_library_is_not_truncated(self):
        result = find_duplicates(self._unique_library(60))
        self.assertEqual(result["count"], 0)
        self.assertIs(
            result["truncated"], False,
            "26+ distinct games used to report truncated because the bucket *key count* was compared",
        )

    def test_an_oversized_group_still_reports_truncation(self):
        state = {
            "games": [
                {"game_id": f"g{index}", "name": "Same Game", "platform": "PC", "path": f"/roms/s{index}"}
                for index in range(30)
            ],
            "playlists": [],
            "trash": [],
        }
        result = find_duplicates(state)
        self.assertIs(result["truncated"], True)

    def test_a_non_object_record_is_refused_not_crashed(self):
        state = {"games": [{"game_id": "g1", "name": "A", "platform": "PC"}, None], "playlists": [], "trash": []}
        with self.assertRaises(ValueError):
            merge_plan(state, [0, 1])

    def test_merge_tolerates_none_playlists_and_trash(self):
        state = {
            "games": [
                {"game_id": "g1", "name": "Game", "platform": "PC", "path": "/roms/a"},
                {"game_id": "g2", "name": "Game", "platform": "PC", "path": "/roms/a"},
            ],
            "playlists": None,
            "trash": None,
        }
        result = apply_merge(state, [0, 1], trash_game=lambda _state, game: dict(game))
        self.assertEqual(result["merged"], 1)
        self.assertEqual(len(state["games"]), 1)
        self.assertEqual(len(state["trash"]), 1)

    def test_distinct_application_dicts_both_survive_the_union(self):
        """`{"command": "a"}` and `{"command": "b"}` used to collapse to one "|||" key."""
        state = {
            "games": [
                {"game_id": "g1", "name": "Game", "platform": "PC", "path": "/roms/a",
                 "applications": [{"command": "run-a"}]},
                {"game_id": "g2", "name": "Game", "platform": "PC", "path": "/roms/a",
                 "applications": [{"command": "run-b"}]},
            ],
            "playlists": [],
            "trash": [],
        }
        plan = merge_plan(state, [0, 1])
        commands = sorted(item["command"] for item in plan["changes"]["applications"]["value"])
        self.assertEqual(commands, ["run-a", "run-b"])

    def test_a_blank_duplicate_does_not_block_a_later_real_value(self):
        """`rating: 0` / `notes: " "` used to win and stop the fill."""
        state = {
            "history": [],
            "playlists": [],
            "trash": [],
            "games": [
                {"game_id": "g1", "name": "Game", "platform": "PC", "path": "/roms/a"},
                {"game_id": "g2", "name": "Game", "platform": "PC", "path": "/roms/a",
                 "rating": 0, "notes": "   ", "year": 0.0},
                {"game_id": "g3", "name": "Game", "platform": "PC", "path": "/roms/a",
                 "rating": 5, "notes": "Great game", "year": 1996},
            ],
        }
        plan = merge_plan(state, [0, 1, 2])
        self.assertEqual(plan["changes"]["rating"]["value"], 5)
        self.assertEqual(plan["changes"]["rating"]["source"], 2)
        self.assertEqual(plan["changes"]["notes"]["value"], "Great game")
        self.assertEqual(plan["changes"]["year"]["value"], 1996)

    def test_float_playtime_is_not_zeroed_in_the_summary_row(self):
        from pkg.parity.parity_duplicates import game_row

        row = game_row(0, {"game_id": "g1", "playtime_seconds": 5400.5, "ra_achievements_earned": 3.0}, {})
        self.assertEqual(row["playtime_seconds"], 5400)
        self.assertEqual(row["achievements"], 3)

    def test_a_value_only_differs_by_field_name_is_not_a_collision(self):
        """The old key joined *sorted values*, so name=A and path=A collided."""
        from pkg.parity.parity_duplicates import _union_list

        merged = _union_list([[{"name": "A"}], [{"path": "A"}]])
        self.assertEqual(len(merged), 2)


def _handler():
    from handlers.library import LibraryHandlers

    class MockHandler(LibraryHandlers):
        def __init__(self):
            self._sent = None
            self.headers = {}

        def send_json(self, code, body):
            self._sent = (code, body)

    return MockHandler()


class DuplicatesPureTests(unittest.TestCase):
    def test_normalize_title_drops_region_and_edition_markers(self):
        self.assertEqual(normalize_title("Chrono Trigger (USA)"), normalize_title("chrono trigger"))
        self.assertEqual(normalize_title("Sonic [Rev A]"), normalize_title("SONIC"))
        self.assertEqual(normalize_title("Game - Disc 1"), normalize_title("Game"))
        self.assertNotEqual(normalize_title("Quake"), normalize_title("Quake II"))

    def test_normalize_path_is_case_and_dot_insensitive(self):
        self.assertEqual(normalize_path("/Games/Roms/../Roms/A.rom"), normalize_path("/games/roms/a.rom"))

    def _state(self):
        return {
            "history": [
                {"game_id": "g2", "game": "Quake", "seconds": 60},
                {"game_id": "g2", "game": "Quake", "seconds": 30},
            ],
            "playlists": [],
            "games": [
                {"game_id": "g1", "name": "Quake (USA)", "platform": "PC", "path": "/roms/quake", "playtime_seconds": 10},
                {"game_id": "g2", "name": "Quake", "platform": "PC", "path": "/roms/quake-local", "playtime_seconds": 500, "cover": "/media/q.png", "tags": ["fps"]},
                {"game_id": "g3", "name": "Quake", "platform": "PC", "path": "/roms/other", "tags": ["retro"]},
                {"game_id": "g4", "name": "Doom", "platform": "PC", "path": "/roms/doom"},
            ],
        }

    def test_find_duplicates_groups_title_collisions(self):
        payload = find_duplicates(self._state())
        self.assertGreaterEqual(payload["count"], 1)
        titles = [group for group in payload["groups"] if group["kind"] == KIND_TITLE]
        self.assertEqual(len(titles), 1)
        self.assertEqual(len(titles[0]["games"]), 3)

    def test_path_and_identity_groups_take_priority(self):
        state = {
            "history": [],
            "games": [
                {"game_id": "same", "name": "One", "platform": "PC", "path": "/roms/a"},
                {"game_id": "same", "name": "Two", "platform": "PC", "path": "/roms/a"},
            ],
        }
        payload = find_duplicates(state)
        self.assertEqual([group["kind"] for group in payload["groups"]], [KIND_IDENTITY])
        path_state = {
            "history": [],
            "games": [
                {"game_id": "g1", "name": "One", "platform": "PC", "path": "/roms/a.ROM",
                 "source_identities": ["test:g1"]},
                {"game_id": "g2", "name": "Two", "platform": "PC", "path": "/roms/A.rom",
                 "source_identities": ["test:g2"]},
            ],
        }
        payload = find_duplicates(path_state)
        self.assertEqual([group["kind"] for group in payload["groups"]], [KIND_PATH])
        # Each game appears in exactly one group.
        seen = [row["id"] for group in payload["groups"] for row in group["games"]]
        self.assertEqual(len(seen), len(set(seen)))

    def test_identity_group_maps_repeated_game_id_to_distinct_indexes(self):
        # Both rows share the same game_id value, so detect_duplicate_identities
        # reports ["same", "same"]; the group must map each occurrence to a
        # distinct row index instead of repeating index 0.
        state = {
            "history": [],
            "games": [
                {"game_id": "same", "name": "One", "platform": "PC", "path": "/roms/a", "source_identity": "steam:123"},
                {"game_id": "same", "name": "Two", "platform": "PC", "path": "/roms/b", "source_identity": "steam:123"},
            ],
        }
        payload = find_duplicates(state)
        identity = [group for group in payload["groups"] if group["kind"] == KIND_IDENTITY]
        self.assertEqual(len(identity), 1)
        rows = identity[0]["games"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(row["id"] for row in rows), [0, 1])

    def test_merge_plan_keeps_history_record_and_unions_fields(self):
        plan = merge_plan(self._state(), [0, 1, 2])
        self.assertEqual(plan["primary"]["game_id"], "g2")
        self.assertEqual(plan["primary"]["sessions"], 2)
        self.assertEqual(plan["changes"]["tags"]["value"], ["fps", "retro"])
        self.assertNotIn("cover", plan["changes"])  # primary already has one

    def test_merge_plan_requires_two_records(self):
        with self.assertRaises(ValueError):
            merge_plan(self._state(), [0])
        with self.assertRaises(ValueError):
            merge_plan(self._state(), [99])

    def test_apply_merge_uses_trash_callback(self):
        state = self._state()
        trashed = []

        def trash_game(current, game):
            entry = {"trash_id": f"trash-{len(trashed)}", "name": game.get("name"), "game": dict(game)}
            trashed.append(entry)
            return entry

        result = apply_merge(state, [0, 1, 2], trash_game=trash_game)
        self.assertEqual(result["merged"], 2)
        self.assertEqual(len(state["games"]), 2)
        self.assertEqual(state["games"][0]["game_id"], "g2")
        self.assertEqual(len(state["trash"]), 2)
        self.assertEqual(sorted(entry["name"] for entry in trashed), ["Quake", "Quake (USA)"])


    def test_apply_merge_keeps_the_kept_game_in_manual_playlists(self):
        """PP-39: two rows shared a game_id, so removing it emptied the playlist."""
        state = {
            "history": [],
            "playlists": [
                {"id": "p1", "name": "Favorites", "type": "manual", "members": ["same", "other"]},
                {"id": "p2", "name": "Smart", "type": "smart", "members": ["same"]},
            ],
            "games": [
                {"game_id": "same", "name": "One", "platform": "PC", "path": "/roms/a"},
                {"game_id": "same", "name": "Two", "platform": "PC", "path": "/roms/b"},
            ],
        }

        result = apply_merge(state, [0, 1])

        self.assertEqual(result["merged"], 1)
        self.assertEqual(1, len(state["games"]))
        self.assertEqual(["same", "other"], state["playlists"][0]["members"])
        self.assertEqual(["same"], state["playlists"][1]["members"])

    def test_apply_merge_remaps_a_duplicate_only_playlist_entry(self):
        # A playlist that held only the absorbed row keeps a member: the entry is
        # remapped onto the kept game instead of dropping out of the playlist.
        state = {
            "history": [],
            "playlists": [{"id": "p1", "name": "Mix", "type": "manual", "members": ["decoy", "elsewhere"]}],
            "games": [
                {"game_id": "keep", "name": "One", "platform": "PC", "path": "/roms/a"},
                {"game_id": "decoy", "name": "Two", "platform": "PC", "path": "/roms/b"},
            ],
        }

        apply_merge(state, [0, 1])

        self.assertEqual(["keep", "elsewhere"], state["playlists"][0]["members"])
        self.assertEqual(1, len(state["games"]))


class DuplicatesRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        os.environ["OPENBOX_DATA_DIR"] = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        os.environ.pop("OPENBOX_DATA_DIR", None)

    def _save(self):
        import openbox
        state = {
            "schema_version": 6,
            "games": [
                {"game_id": "g1", "name": "Quake (USA)", "platform": "PC", "path": "/roms/quake", "playtime_seconds": 10},
                {"game_id": "g2", "name": "Quake", "platform": "PC", "path": "/roms/quake-2", "playtime_seconds": 500},
            ],
            "playlists": [],
            "settings": {},
            "profiles": {},
            "history": [{"game_id": "g2", "game": "Quake", "seconds": 60}],
        }
        openbox.STATE_STORE.save(state)

    def test_routes_registered(self):
        from routes.registry import all_routes
        paths = {(entry.method, entry.path) for entry in all_routes()}
        self.assertIn(("GET", "/api/v2/library/duplicates"), paths)
        self.assertIn(("POST", "/api/v2/library/duplicates/preview"), paths)
        self.assertIn(("POST", "/api/v2/library/duplicates/merge"), paths)

    def test_merge_route_moves_duplicate_to_trash(self):
        self._save()
        handler = _handler()
        handler._api_post_api_v2_library_duplicates_preview({"ids": [0, 1]})
        status, plan = handler._sent
        self.assertEqual(status, 200)
        self.assertEqual(plan["primary"]["game_id"], "g2")

        handler = _handler()
        handler._api_post_api_v2_library_duplicates_merge({"ids": [0, 1]})
        status, result = handler._sent
        self.assertEqual(status, 200)
        self.assertEqual(result["merged"], 1)

        from webapp_state import load_state_view
        state = load_state_view()
        self.assertEqual([game["game_id"] for game in state["games"]], ["g2"])
        self.assertEqual(len(state["trash"]), 1)

    def test_merge_route_rejects_bad_payload(self):
        from api_errors import BadRequest
        self._save()
        with self.assertRaises(BadRequest):
            _handler()._api_post_api_v2_library_duplicates_merge({"ids": [0]})
        with self.assertRaises(BadRequest):
            _handler()._api_post_api_v2_library_duplicates_preview({"ids": "x"})
        with self.assertRaises(BadRequest):
            _handler()._api_post_api_v2_library_duplicates_preview({"ids": [98, 99]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
