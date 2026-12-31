"""Tests for pkg.parity.parity_constellation."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity import parity_constellation as constellation  # noqa: E402
from pkg.parity.parity_constellation import _family, build_graph  # noqa: E402


class ParityConstellationTests(unittest.TestCase):
    def _game(self, **kwargs):
        defaults = {
            "id": 1,
            "game_id": "g-1",
            "name": "Game",
            "platform": "SNES",
            "series": "",
            "developer": "",
            "publisher": "",
            "genre": "Action",
            "playtime_seconds": 0,
            "play_count": 0,
            "favorite": False,
            "cover": "",
            "has_cover": False,
            "year": 1996,
        }
        defaults.update(kwargs)
        return defaults

    def test_empty_library(self):
        result = build_graph([], [], limit=400)
        self.assertEqual(result["nodes"], [])
        self.assertEqual(result["edges"], [])
        self.assertEqual(result["kinds"], ["co_played", "developer", "genre", "platform_family", "publisher", "series"])

    def test_series_edge(self):
        games = [
            self._game(id=1, game_id="g-1", name="Mario 1", series="Mario"),
            self._game(id=2, game_id="g-2", name="Mario 2", series="Mario"),
            self._game(id=3, game_id="g-3", name="Other", series="Other"),
        ]
        result = build_graph(games, [], kinds={"series"}, limit=400)
        self.assertEqual(len(result["edges"]), 1)
        self.assertEqual(result["edges"][0]["kind"], "series")

    def test_developer_beats_genre(self):
        games = [
            self._game(id=1, game_id="g-1", name="A", developer="id", genre="Platform"),
            self._game(id=2, game_id="g-2", name="B", developer="id", genre="RPG"),
        ]
        result = build_graph(games, [], limit=400)
        self.assertEqual(result["edges"][0]["kind"], "developer")

    def test_platform_family_edge(self):
        games = [
            self._game(id=1, game_id="g-1", name="A", platform="SNES"),
            self._game(id=2, game_id="g-2", name="B", platform="NES"),
        ]
        result = build_graph(games, [], kinds={"platform_family"}, limit=400)
        self.assertEqual(len(result["edges"]), 1)

    def test_co_play_window(self):
        games = [
            self._game(id=1, game_id="g-1"),
            self._game(id=2, game_id="g-2"),
            self._game(id=3, game_id="g-3"),
        ]
        history = [
            {"game_id": "g-1", "started": "2026-01-01T12:00:00Z"},
            {"game_id": "g-2", "started": "2026-01-02T12:00:00Z"},  # within 7 days
            {"game_id": "g-3", "started": "2026-01-09T12:00:00Z"},  # 8 days out
        ]
        result = build_graph(games, history, kinds={"co_played"}, limit=400)
        pairs = {(e["s"], e["t"]) for e in result["edges"]}
        self.assertIn((0, 1), pairs)
        self.assertNotIn((0, 2), pairs)

    def test_limit_truncated(self):
        games = [self._game(id=i, game_id=f"g-{i}", playtime_seconds=i * 60) for i in range(1, 10)]
        result = build_graph(games, [], limit=5)
        self.assertEqual(len(result["nodes"]), 5)
        self.assertTrue(result["truncated"])

    def test_unknown_kinds_ignored(self):
        games = [self._game(id=1, game_id="g-1"), self._game(id=2, game_id="g-2", genre="Action")]
        result = build_graph(games, [], kinds={"bad_kind", "genre"}, limit=400)
        self.assertEqual(result["kinds"], ["genre"])


class ConstellationGenreTokenTests(unittest.TestCase):
    """PP-231: `genre` is a comma-separated list, not a single value."""

    def _edge_pairs(self, result):
        return [(e["s"], e["t"]) for e in result["edges"]]

    def test_reordered_and_partial_genres_share_an_edge(self):
        games = [
            {"id": 1, "game_id": "a", "name": "A", "genre": "Action, RPG"},
            {"id": 2, "game_id": "b", "name": "B", "genre": "RPG, Action"},
            {"id": 3, "game_id": "c", "name": "C", "genre": "Action, Adventure"},
            {"id": 4, "game_id": "d", "name": "D", "genre": "Puzzle"},
        ]
        result = build_graph(games, [], kinds={"genre"}, limit=400)
        self.assertEqual(self._edge_pairs(result), [(0, 1), (0, 2), (1, 2)])
        self.assertEqual({e["kind"] for e in result["edges"]}, {"genre"})

    def test_partial_overlap_only_on_a_shared_token(self):
        games = [
            {"id": 1, "game_id": "a", "name": "A", "genre": "Action, Adventure"},
            {"id": 2, "game_id": "b", "name": "B", "genre": "Adventure"},
            {"id": 3, "game_id": "c", "name": "C", "genre": "Simulation"},
        ]
        result = build_graph(games, [], kinds={"genre"}, limit=400)
        self.assertEqual(self._edge_pairs(result), [(0, 1)])

    def test_empty_and_missing_genres_never_match(self):
        games = [
            {"id": 1, "game_id": "a", "name": "A", "genre": ""},
            {"id": 2, "game_id": "b", "name": "B", "genre": ", "},
            {"id": 3, "game_id": "c", "name": "C"},
        ]
        result = build_graph(games, [], kinds={"genre"}, limit=400)
        self.assertEqual(result["edges"], [])


class ConstellationPlatformFamilyTests(unittest.TestCase):
    """PP-231: canonical `emulator_defs/*.yaml` platforms and stored casing."""

    def test_emulator_defs_platforms_have_a_family(self):
        expected = {
            "Nintendo Switch": "Nintendo",   # eden-switch.yaml
            "Microsoft MS-DOS": "Computer",  # dosbox-staging-dos.yaml
            "Amiga": "Commodore",            # amiga-whdload.yaml / retroarch-amiga.yaml
            # The pre-3.2.1 retroarch-amiga.yaml spelling: libraries imported
            # then still carry it, so it keeps its family.
            "Commodore Amiga": "Commodore",
            "WiiWare": "Nintendo",           # dolphin-wiiware.yaml
            "Virtual Boy": "Nintendo",       # retroarch-virtualboy.yaml
            "Neo Geo Pocket": "Arcade",      # retroarch-ngp.yaml
        }
        for platform, family in expected.items():
            self.assertEqual(_family(platform), family, platform)

    def test_lookup_is_case_and_padding_insensitive(self):
        self.assertEqual(_family("Nintendo Switch"), _family("nintendo switch"))
        self.assertEqual(_family("snes"), "Nintendo")
        self.assertEqual(_family("  SNES  "), "Nintendo")
        self.assertEqual(_family(None), "Other")
        self.assertEqual(_family(""), "Other")
        self.assertEqual(_family("Unknown Thing"), "Other")

    def test_emulator_defs_platform_forms_a_family_edge(self):
        games = [
            {"id": 1, "game_id": "a", "name": "A", "platform": "Nintendo Switch"},
            {"id": 2, "game_id": "b", "name": "B", "platform": "snes"},
        ]
        result = build_graph(games, [], kinds={"platform_family"}, limit=400)
        self.assertEqual([(e["s"], e["t"], e["kind"]) for e in result["edges"]],
                         [(0, 1, "platform_family")])


class BoundaryAndFallbackTests(unittest.TestCase):
    """PP-230: boundary dates, fallback ids, symmetric co-play, bad casts."""

    @staticmethod
    def _game(gid=None, name="G", platform="SNES", playtime=0, plays=0, manual=0):
        game = {"name": name, "platform": platform,
                "playtime_seconds": playtime, "play_count": plays}
        if manual:
            game["manual_playtime_seconds"] = manual
        if gid is not None:
            game["game_id"] = gid
        return game

    def test_boundary_dates_do_not_raise(self):
        games = [self._game("a", name="A"), self._game("b", name="B")]
        history = [
            {"game_id": "a", "started": "0001-01-01T10:00:00"},
            {"game_id": "b", "started": "0001-01-02T10:00:00"},
            {"game_id": "a", "started": "9999-12-31T10:00:00"},
            {"game_id": "b", "started": "9999-12-30T10:00:00"},
        ]
        graph = constellation.build_graph(games, history, kinds=["co_played"])
        self.assertTrue(any(edge["kind"] == "co_played" for edge in graph["edges"]), graph)

    def test_games_without_game_id_still_get_co_played_edges(self):
        games = [self._game(None, name="A", platform="PC"), self._game(None, name="B", platform="PC")]
        games[0]["id"], games[1]["id"] = 1, 2
        history = [
            {"game_id": "1", "started": "2026-01-01T10:00:00"},
            {"game_id": "2", "started": "2026-01-02T10:00:00"},
        ]
        graph = constellation.build_graph(games, history, kinds=["co_played"])
        node_ids = [node["game_id"] for node in graph["nodes"]]
        self.assertEqual(set(node_ids), {"1", "2"})
        self.assertEqual([edge["kind"] for edge in graph["edges"]], ["co_played"])

    def test_co_play_weight_is_symmetric(self):
        # A on one day, B on five days inside the window.
        early = [self._game("a", name="A", platform="PC"), self._game("b", name="B", platform="PC")]
        late = [self._game("b", name="B", platform="PC"), self._game("a", name="A", platform="PC")]
        history = [{"game_id": "a", "started": "2026-01-01T10:00:00"}] + [
            {"game_id": "b", "started": f"2026-01-0{day}T10:00:00"} for day in range(1, 6)
        ]
        one = constellation.build_graph(early, history, kinds=["co_played"])["edges"]
        two = constellation.build_graph(late, history, kinds=["co_played"])["edges"]
        self.assertEqual([edge["w"] for edge in one], [edge["w"] for edge in two])
        self.assertEqual(one[0]["w"], 0.6)

    def test_malformed_playtime_and_entries_do_not_raise(self):
        games = [
            {"game_id": "a", "name": "A", "platform": "SNES",
             "playtime_seconds": "bad", "play_count": "?"},
            {"game_id": "b", "name": "B", "platform": "SNES",
             "manual_playtime_seconds": 7200},
        ]
        history = ["garbage", {"game_id": "a", "started": "not-a-date"}, None]
        graph = constellation.build_graph(games, history)
        self.assertEqual(len(graph["nodes"]), 2)
        by_id = {node["game_id"]: node for node in graph["nodes"]}
        self.assertEqual(by_id["b"]["playtime_seconds"], 7200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
