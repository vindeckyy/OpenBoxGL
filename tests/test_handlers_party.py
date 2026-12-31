"""Tests for handlers/party.py."""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from api_errors import BadRequest, NotFound  # noqa: E402

import web_app  # noqa: E402
import handlers.party as party_module  # noqa: E402


def sample_state():
    return {
        "games": [
            {"id": 1, "game_id": "g-1", "name": "Mario Kart", "platform": "SNES",
             "path_exists": True, "max_players": 4, "rating": 5},
            {"id": 2, "game_id": "g-2", "name": "Street Fighter", "platform": "Arcade",
             "path_exists": True, "max_players": 2, "rating": 4},
            {"id": 3, "game_id": "g-3", "name": "Solo Quest", "platform": "SNES",
             "path_exists": True, "max_players": 1, "rating": 5},
        ],
        "settings": {},
    }


class PartyHandlerTest(unittest.TestCase):
    def setUp(self):
        self.store = {"state": sample_state()}
        self._orig_load = party_module.load_state
        self._orig_transact = party_module.transact_state
        store = self.store
        party_module.load_state = lambda: store["state"]

        def fake_transact(mutator):
            return store["state"], mutator(store["state"])

        party_module.transact_state = fake_transact
        self.addCleanup(self._restore)

    def _restore(self):
        party_module.load_state = self._orig_load
        party_module.transact_state = self._orig_transact

    def handler(self, body=b"{}"):
        h = web_app.Handler.__new__(web_app.Handler)
        h.responses = []
        h.headers = {"Content-Length": str(len(body))}
        h.rfile = io.BytesIO(body)
        h.sent_headers = []
        h.send_json = lambda status, payload: h.responses.append((status, payload))
        h.send_response = lambda status: h.sent_headers.append(("status", status))
        h.headers_common = lambda content_type: h.sent_headers.append(("content-type", content_type))
        h.send_header = lambda name, value: h.sent_headers.append((name, value))
        h.end_headers = lambda: None
        h.wfile = io.BytesIO()
        return h

    def build(self, payload):
        h = self.handler()
        h._api_post_api_v2_party_queue(payload)
        return h.responses[0]

    def test_build_queue_happy(self):
        status, payload = self.build({"players": 2, "minutes": 0})
        self.assertEqual(status, 200)
        # g-3 is single-player only; rating 5 sorts first.
        self.assertEqual(payload["queue"], ["g-1", "g-2"])
        self.assertEqual(payload["count"], 2)
        self.assertIsNone(payload["empty_reason"])
        # Persisted through settings.
        self.assertEqual(self.store["state"]["settings"]["party_queue"], ["g-1", "g-2"])
        self.assertEqual(self.store["state"]["settings"]["party_players"], 2)
        self.assertEqual(self.store["state"]["settings"]["party_index"], 0)

    def test_build_queue_empty_explains_why(self):
        self.store["state"]["games"] = [
            {"id": 9, "game_id": "g-9", "name": "Solo", "platform": "SNES",
             "path_exists": True, "max_players": 1, "rating": 5},
        ]
        status, payload = self.build({"players": 2, "minutes": 0})
        self.assertEqual(status, 200)
        self.assertEqual(payload["queue"], [])
        self.assertEqual(payload["count"], 0)
        self.assertIn("2 players", payload["empty_reason"])
        self.assertEqual(payload["excluded"]["too_few_players"], 1)

    def test_build_bad_players(self):
        for bad in (1, 9, 0, "four", None):
            with self.assertRaises(BadRequest, msg=f"players={bad!r}"):
                self.build({"players": bad})

    def test_build_bad_minutes(self):
        with self.assertRaises(BadRequest):
            self.build({"players": 2, "minutes": -5})
        with self.assertRaises(BadRequest):
            self.build({"players": 2, "minutes": "long"})

    def test_build_non_object_body(self):
        h = self.handler()
        with self.assertRaises(BadRequest):
            h._api_post_api_v2_party_queue([1, 2])

    def test_games_with_missing_files_are_excluded_from_the_queue(self):
        """PC-125: raw library rows carry no path_exists, so nothing was filtered."""
        self.store["state"] = {
            "games": [
                {
                    "id": 1,
                    "game_id": "g-missing",
                    "name": "Gone",
                    "platform": "SNES",
                    "path": "/nonexistent/openbox-pc125/game.sfc",
                    "max_players": 4,
                    "rating": 5,
                },
                {
                    "id": 2,
                    "game_id": "g-present",
                    "name": "Here",
                    "platform": "SNES",
                    "path": str(Path(__file__).resolve()),
                    "max_players": 4,
                    "rating": 5,
                },
            ],
            "settings": {},
        }
        status, payload = self.build({"players": 2})
        self.assertEqual(status, 200)
        self.assertEqual(payload["queue"], ["g-present"])
        self.assertEqual(payload["excluded"]["unusable_path"], 1)

    def test_query_filters_the_candidate_pool(self):
        status, payload = self.build({"players": 2, "query": "platform:SNES"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["queue"], ["g-1"])
        self.assertEqual(payload["matched"], 2)
        self.assertEqual(payload["query"], "platform:SNES")

    def test_seed_is_echoed_and_reproducible(self):
        _status, first = self.build({"players": 2, "seed": "00000001"})
        _status, second = self.build({"players": 2, "seed": "00000001"})
        self.assertEqual(first["seed"], "00000001")
        self.assertEqual(first["queue"], second["queue"])
        _status, generated = self.build({"players": 2})
        self.assertRegex(generated["seed"], r"^[0-9a-f]{8}$")

    def test_bad_seed_is_rejected(self):
        for seed in ("xyz", "ABCDEF12", "123"):
            with self.assertRaises(BadRequest):
                self.build({"players": 2, "seed": seed})

    def test_deck_routes_save_list_delete(self):
        h = self.handler()
        h._api_post_api_v2_party_decks({
            "name": "Co-op", "query": "platform:SNES", "players": 4, "minutes": 30,
        })
        status, payload = h.responses[-1]
        self.assertEqual(status, 200)
        self.assertEqual(payload["deck"]["name"], "Co-op")
        self.assertEqual(self.store["state"]["party_decks"][0]["players"], 4)

        h2 = self.handler()
        h2._api_get_api_v2_party_decks(urlparse("/api/v2/party/decks"))
        self.assertEqual(h2.responses[-1][1]["decks"][0]["query"], "platform:SNES")

        h3 = self.handler()
        h3._api_post_api_v2_party_decks_delete({"name": "Co-op"})
        self.assertEqual(h3.responses[-1][0], 200)
        self.assertEqual(self.store["state"]["party_decks"], [])

        h4 = self.handler()
        with self.assertRaises(NotFound):
            h4._api_post_api_v2_party_decks_delete({"name": "Co-op"})

    def test_query_validation_errors(self):
        for bad in (123, [], "x" * 501):
            with self.assertRaises(BadRequest):
                self.build({"players": 2, "query": bad})
        with mock.patch.object(party_module, "parse_query", side_effect=ValueError("bad query")):
            with self.assertRaises(BadRequest):
                self.build({"players": 2, "query": "x"})

    def test_deck_validation_errors(self):
        h = self.handler()
        with self.assertRaises(BadRequest):
            h._api_post_api_v2_party_decks([])
        with self.assertRaises(BadRequest):
            h._api_post_api_v2_party_decks({"name": "Bad", "players": 9})
        with self.assertRaises(BadRequest):
            h._api_post_api_v2_party_decks({"name": "Bad", "query": {"x": 1}})
        h2 = self.handler()
        with self.assertRaises(BadRequest):
            h2._api_post_api_v2_party_decks_delete([])
        with self.assertRaises(BadRequest):
            h2._api_post_api_v2_party_decks_delete({"name": ""})

    def test_get_queue_round_trip(self):
        self.build({"players": 2})
        h = self.handler()
        h._api_get_api_v2_party_queue(urlparse("/api/v2/party/queue"))
        status, payload = h.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"queue": ["g-1", "g-2"], "index": 0})

    def test_get_queue_empty(self):
        h = self.handler()
        h._api_get_api_v2_party_queue(urlparse("/api/v2/party/queue"))
        status, payload = h.responses[0]
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"queue": [], "index": 0})

    def test_next_advances_and_wraps(self):
        self.build({"players": 2})
        h = self.handler()
        h._api_post_api_v2_party_next({})
        self.assertEqual(h.responses[0][0], 200)
        self.assertEqual(
            h.responses[0][1], {"game_id": "g-2", "name": "Street Fighter", "index": 1}
        )
        h2 = self.handler()
        h2._api_post_api_v2_party_next({})
        # Wraps back to the head of the queue.
        self.assertEqual(
            h2.responses[0][1], {"game_id": "g-1", "name": "Mario Kart", "index": 0}
        )

    def test_next_empty_queue_400(self):
        h = self.handler()
        with self.assertRaises(BadRequest):
            h._api_post_api_v2_party_next({})

    def test_next_unknown_game_id_uses_id_as_name(self):
        self.store["state"]["settings"] = {
            "party_queue": ["g-zzz"],
            "party_players": 2,
            "party_index": 0,
        }
        # Two entries needed for wrap math; single entry wraps to itself.
        h = self.handler()
        h._api_post_api_v2_party_next({})
        self.assertEqual(h.responses[0][1], {"game_id": "g-zzz", "name": "g-zzz", "index": 0})

    def test_next_advances_from_live_index_not_stale_read(self):
        # Regression: two concurrent "next" presses both read party_index=0
        # and both wrote 1, losing an advance. The index must come from the
        # live state inside the transaction.
        import copy

        self.store["state"]["settings"] = {
            "party_queue": ["g-1", "g-2", "g-3"],
            "party_players": 2,
            "party_index": 0,
        }
        stale = copy.deepcopy(self.store["state"])
        # Another request already advanced the live queue to index 1.
        self.store["state"]["settings"]["party_index"] = 1
        party_module.load_state = lambda: stale
        h = self.handler()
        h._api_post_api_v2_party_next({})
        self.assertEqual(h.responses[0][1], {"game_id": "g-3", "name": "Solo Quest", "index": 2})
        self.assertEqual(self.store["state"]["settings"]["party_index"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
