"""Tests for pkg/parity/parity_party.py."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_party import (  # noqa: E402
    COUCH_PLATFORMS,
    PARTY_QUEUE_LIMIT,
    build_party_queue,
    delete_deck,
    eligible_party_games,
    empty_queue_reason,
    list_decks,
    normalize_decks,
    queue_exclusion_breakdown,
    save_deck,
)
from pkg.parity.parity_party import _stable_id  # noqa: E402


def game(game_id, **overrides):
    base = {
        "id": game_id,
        "game_id": f"g-{game_id}",
        "name": f"Game {game_id}",
        "platform": "SNES",
        "path": "/bin/true",
        "path_exists": True,
        "max_players": 4,
        "rating": 3,
    }
    base.update(overrides)
    return base


class EligiblePartyGamesTest(unittest.TestCase):
    def test_console_qualifies_without_controller_flag(self):
        games = [game(1)]
        self.assertEqual(len(eligible_party_games(games, players=2)), 1)

    def test_pc_requires_controller_support(self):
        pc = game(1, platform="PC", controller_support="")
        self.assertEqual(eligible_party_games([pc], players=2), [])
        pc["controller_support"] = "Gamepad"
        self.assertEqual(len(eligible_party_games([pc], players=2)), 1)

    def test_unknown_platform_requires_controller_support(self):
        weird = game(1, platform="Some Future Console")
        self.assertEqual(eligible_party_games([weird], players=2), [])
        weird["controller_support"] = "Yes"
        self.assertEqual(len(eligible_party_games([weird], players=2)), 1)

    def test_max_players_filter(self):
        solo = game(1, max_players=1)
        duo = game(2, max_players=2)
        self.assertEqual([g["game_id"] for g in eligible_party_games([solo, duo], players=2)], ["g-2"])

    def test_hidden_and_bigbox_flags_excluded(self):
        hidden = game(1, hidden=True)
        bigbox_hidden = game(2, hide_in_bigbox=True)
        visible = game(3)
        self.assertEqual(
            [g["game_id"] for g in eligible_party_games([hidden, bigbox_hidden, visible], players=2)],
            ["g-3"],
        )

    def test_missing_path_excluded_unless_store_installed(self):
        missing = game(1, path_exists=False)
        self.assertEqual(eligible_party_games([missing], players=2), [])
        missing["store_installed"] = True
        self.assertEqual(len(eligible_party_games([missing], players=2)), 1)

    def test_non_dict_entries_skipped(self):
        self.assertEqual(eligible_party_games([None, "junk", game(1)], players=2), [game(1)])


class BuildPartyQueueTest(unittest.TestCase):
    def test_empty_library(self):
        self.assertEqual(build_party_queue([]), [])

    def test_rating_descending(self):
        games = [game(1, rating=1), game(2, rating=5), game(3, rating=3)]
        queue = build_party_queue(games)
        self.assertEqual(queue[0], "g-2")

    def test_cap_at_limit(self):
        games = [game(i, rating=5) for i in range(60)]
        queue = build_party_queue(games)
        self.assertEqual(len(queue), PARTY_QUEUE_LIMIT)
        self.assertEqual(len(queue), 50)

    def test_explicit_limit(self):
        games = [game(i, rating=5) for i in range(10)]
        self.assertEqual(len(build_party_queue(games, limit=4)), 4)

    def test_minutes_budget_skips_marathon_games(self):
        # 30-minute session: a game averaging 3h per sitting is out
        # (budget is 3x the session length, same factor as the picker).
        marathon = game(1, play_count=4, playtime_seconds=4 * 3 * 3600)
        quick = game(2, play_count=10, playtime_seconds=10 * 1200)
        queue = build_party_queue([marathon, quick], minutes=30)
        self.assertEqual(queue, ["g-2"])

    def test_minutes_zero_disables_budget(self):
        marathon = game(1, play_count=4, playtime_seconds=4 * 3 * 3600)
        self.assertEqual(build_party_queue([marathon], minutes=0), ["g-1"])

    def test_returns_game_ids(self):
        games = [game(1), game(2)]
        queue = build_party_queue(games)
        self.assertEqual(set(queue), {"g-1", "g-2"})

    def test_couch_platforms_cover_consoles_and_arcade(self):
        for platform in ("SNES", "PlayStation 2", "Xbox 360", "Arcade", "Switch"):
            self.assertIn(platform, COUCH_PLATFORMS)
        for platform in ("PC", "Windows", "Linux", "macOS"):
            self.assertNotIn(platform, COUCH_PLATFORMS)


class QueueExclusionBreakdownTest(unittest.TestCase):
    def test_empty_library(self):
        breakdown = queue_exclusion_breakdown([])
        self.assertEqual(breakdown["total"], 0)
        self.assertIn("import games", empty_queue_reason(breakdown))

    def test_missing_max_players_is_top_blocker(self):
        games = [game(1, max_players=None), game(2, max_players=None)]
        breakdown = queue_exclusion_breakdown(games, players=2)
        self.assertEqual(breakdown, {
            "total": 2, "hidden": 0, "unusable_path": 0, "too_few_players": 2,
            "no_controller_or_platform": 0, "over_budget": 0,
        })
        self.assertIn("2 players", empty_queue_reason(breakdown, 2))

    def test_mirrors_eligibility_rules(self):
        games = [
            game(1, hidden=True),
            game(2, path_exists=False),
            game(3, platform="PC", controller_support="", max_players=4),
            game(4, play_count=4, playtime_seconds=4 * 3 * 3600),
        ]
        breakdown = queue_exclusion_breakdown(games, players=2, minutes=30)
        self.assertEqual(breakdown["hidden"], 1)
        self.assertEqual(breakdown["unusable_path"], 1)
        self.assertEqual(breakdown["no_controller_or_platform"], 1)
        self.assertEqual(breakdown["over_budget"], 1)
        # budget is a build-time filter only: g-4 stays eligible, the rest drop
        self.assertEqual([g["game_id"] for g in eligible_party_games(games, players=2)], ["g-4"])

    def test_reason_names_largest_blocker(self):
        breakdown = {"total": 5, "hidden": 0, "unusable_path": 4,
                     "too_few_players": 1, "no_controller_or_platform": 0, "over_budget": 0}
        self.assertIn("missing game files", empty_queue_reason(breakdown))


class SeededDrawTest(unittest.TestCase):
    def test_same_seed_is_order_independent(self):
        games = [game(i) for i in range(8)]
        self.assertEqual(
            build_party_queue(games, seed=1234),
            build_party_queue(list(reversed(games)), seed=1234),
        )

    def test_different_seed_changes_tiebreak(self):
        games = [game(i) for i in range(8)]
        self.assertNotEqual(
            build_party_queue(games, seed=1),
            build_party_queue(games, seed=2),
        )

    def test_no_seed_keeps_working(self):
        self.assertEqual(len(build_party_queue([game(1), game(2)])), 2)


class DeckTest(unittest.TestCase):
    def test_save_list_upsert_and_delete(self):
        state = {"party_decks": []}
        deck = save_deck(state, name="Co-op", query="platform:SNES", players=4, minutes=30)
        self.assertEqual(deck["players"], 4)
        self.assertEqual(len(list_decks(state)), 1)
        save_deck(state, name="Co-op", query="platform:NES", players=2, minutes=0)
        self.assertEqual(list_decks(state), [{"name": "Co-op", "query": "platform:NES", "players": 2, "minutes": 0}])
        self.assertTrue(delete_deck(state, "Co-op"))
        self.assertFalse(delete_deck(state, "Co-op"))
        self.assertEqual(list_decks(state), [])

    def test_delete_matches_the_way_save_deduplicates(self):
        # PP-196: save_deck and normalize_decks dedupe on strip().casefold(),
        # so a differently-cased or padded name must still delete.
        state = {"party_decks": []}
        save_deck(state, name="Friday Night", players=2, minutes=0)
        self.assertTrue(delete_deck(state, "friday night"))
        self.assertEqual(list_decks(state), [])

        save_deck(state, name="  Friday Night  ", players=2, minutes=0)
        self.assertTrue(delete_deck(state, " Friday Night "))
        self.assertEqual(list_decks(state), [])

        save_deck(state, name="Co-op", players=2, minutes=0)
        self.assertFalse(delete_deck(state, "co-op2"))

    def test_bounds_and_invalid_query(self):
        state = {"party_decks": []}
        with self.assertRaises(ValueError):
            save_deck(state, name="", players=2, minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Bad", players=9, minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Bad", players=2, minutes=1441)
        with self.assertRaises(ValueError):
            save_deck(state, name="x" * 61, players=2, minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Long", query="x" * 501, players=2, minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Bad", query={"x": 1}, players=2, minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Bad", query="", players="four", minutes=0)
        with self.assertRaises(ValueError):
            save_deck(state, name="Bad", query="", players=2, minutes="long")

    def test_deck_count_and_parse_failure(self):
        state = {"party_decks": [
            {"name": f"Deck {index}", "query": "", "players": 2, "minutes": 0}
            for index in range(20)
        ]}
        with self.assertRaises(ValueError):
            save_deck(state, name="Twenty-first", players=2, minutes=0)
        with mock.patch("pkg.parity.parity_query.parse_query", side_effect=ValueError("bad")):
            with self.assertRaises(ValueError):
                save_deck(state, name="New", query="x", players=2, minutes=0)

    def test_non_list_state_is_reset_or_refused(self):
        state = {"party_decks": "bad"}
        save_deck(state, name="Good", players=2, minutes=0)
        self.assertEqual(state["party_decks"][0]["name"], "Good")
        self.assertFalse(delete_deck({"party_decks": "bad"}, "Good"))

    def test_normalize_caps_at_twenty(self):
        state = {"party_decks": [
            {"name": f"Deck {index}", "query": "", "players": 2, "minutes": 0}
            for index in range(25)
        ]}
        self.assertTrue(normalize_decks(state))
        self.assertEqual(len(state["party_decks"]), 20)

    def test_normalize_repairs_garbage_and_caps(self):
        state = {"party_decks": [
            {"name": "Good", "query": "", "players": 2, "minutes": 0},
            "junk",
            {"name": "", "players": 2},
            {"name": "Good", "players": 2},
        ]}
        self.assertTrue(normalize_decks(state))
        self.assertEqual(list_decks(state), [{"name": "Good", "query": "", "players": 2, "minutes": 0}])


class StableIdTests(unittest.TestCase):
    """PP-196: a numeric ``id`` of 0 is a real identity, not a missing one."""

    def test_zero_id_games_survive_the_party_queue(self):
        queue = build_party_queue(
            [{"id": 0, "name": "Smash", "platform": "SNES", "max_players": 4}],
            players=2,
        )
        self.assertEqual(queue, ["0"])

    def test_game_id_wins_over_numeric_id(self):
        self.assertEqual(_stable_id({"game_id": "g1", "id": 0}), "g1")
        self.assertEqual(_stable_id({"id": 0}), "0")
        self.assertEqual(_stable_id({"id": None}), "")


class ControllerSupportTruthinessTests(unittest.TestCase):
    """PP-196: Rust and Python must agree on boolean ``controller_support``."""

    def _eligible(self, value):
        game = {"game_id": "g", "name": "X", "platform": "PC", "max_players": 4,
                "path_exists": True, "controller_support": value}
        return bool(eligible_party_games([game], players=2))

    def test_boolean_true_counts_as_support(self):
        self.assertTrue(self._eligible(True))

    def test_boolean_false_does_not(self):
        self.assertFalse(self._eligible(False))

    def test_string_and_numeric_forms(self):
        self.assertTrue(self._eligible("full"))
        self.assertFalse(self._eligible(""))
        self.assertFalse(self._eligible(None))
        self.assertTrue(self._eligible(1))
        self.assertFalse(self._eligible(0))


if __name__ == "__main__":
    unittest.main()
