"""IGDB provider hardening: Apicalypse escaping and unexpected JSON shapes (PP-174)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity import parity_igdb  # noqa: E402


class _Response(io.BytesIO):
    """Minimal urlopen response stand-in."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _responder(payload, captured):
    def opener(request, timeout=None):
        captured.append((getattr(request, "full_url", ""), request.data))
        body = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode()
        return _Response(body)

    return opener


class ApicalypseEscapingTests(unittest.TestCase):
    def test_escape_drops_everything_that_breaks_a_string_literal(self):
        self.assertEqual(parity_igdb._escape_apicalypse("Hack\\"), "Hack")
        self.assertEqual(parity_igdb._escape_apicalypse('He said "hi"'), "He said hi")
        self.assertEqual(parity_igdb._escape_apicalypse("line\r\nbreak\ttab"), "linebreaktab")

    def test_search_query_never_ends_with_a_trailing_backslash(self):
        captured = []
        with mock.patch.object(parity_igdb, "igdb_request", return_value=[]) as request:
            parity_igdb.search_games("Hack\\", limit=5)
        query = request.call_args[0][1]
        self.assertIn('search "Hack"', query)
        self.assertNotIn('Hack\\', query)
        self.assertEqual(captured, [])


class JsonShapeTests(unittest.TestCase):
    def test_null_expansions_are_treated_as_empty(self):
        records = [
            {
                "id": 1,
                "name": "Null Fields",
                "genres": None,
                "platforms": None,
                "involved_companies": None,
            }
        ]
        with mock.patch.object(parity_igdb, "igdb_request", return_value=records):
            results = parity_igdb.search_games("Null Fields")
            fetched = parity_igdb.fetch_game(1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["genres"], "")
        self.assertEqual(results[0]["platforms"], "")
        self.assertEqual(fetched["genre"], "")
        self.assertEqual(fetched["developer"], "")

    def test_error_object_instead_of_a_list_does_not_crash(self):
        with mock.patch.object(parity_igdb, "igdb_request", return_value={"message": "nope"}):
            self.assertEqual(parity_igdb.search_games("Anything"), [])
            with self.assertRaises(ValueError):
                parity_igdb.fetch_game(7)
            self.assertIsNone(parity_igdb._fetch_time_to_beat(7))

    def test_non_dict_records_are_skipped(self):
        records = ["text", None, {"id": 2, "name": "Real"}]
        with mock.patch.object(parity_igdb, "igdb_request", return_value=records):
            results = parity_igdb.search_games("Real")
        self.assertEqual([item["name"] for item in results], ["Real"])


class TokenShapeTests(unittest.TestCase):
    def test_non_object_token_response_raises_value_error(self):
        captured = []
        parity_igdb._TOKEN_CACHE.update({"client_id": "", "value": "", "expires": 0.0})
        with mock.patch.object(parity_igdb, "urlopen", _responder([1, 2, 3], captured)):
            with self.assertRaises(ValueError):
                parity_igdb.access_token("client", "secret")

    def test_non_string_access_token_is_rejected(self):
        captured = []
        parity_igdb._TOKEN_CACHE.update({"client_id": "", "value": "", "expires": 0.0})
        with mock.patch.object(parity_igdb, "urlopen", _responder({"access_token": 5}, captured)):
            with self.assertRaises(ValueError):
                parity_igdb.access_token("client", "secret")


if __name__ == "__main__":
    unittest.main()
