"""Tests for the ScreenScraper provider (pkg/parity/parity_screenscraper + handler)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit


def _no_env_load():
    # Keep tests hermetic: pretend .env discovery already ran.
    return mock.patch("env_config._env_bootstrapped", True)


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity import parity_screenscraper as ss  # noqa: E402
from updates import VERSION  # noqa: E402


class PlatformMappingTest(unittest.TestCase):
    def test_known_platforms(self):
        self.assertEqual(ss.system_id_for_platform("SNES"), 4)
        self.assertEqual(ss.system_id_for_platform("playstation"), 2)
        self.assertEqual(ss.system_id_for_platform("  Arcade  "), 11)

    def test_unknown_platform(self):
        self.assertIsNone(ss.system_id_for_platform("Toaster"))
        self.assertIsNone(ss.system_id_for_platform(""))

    def test_region_codes(self):
        self.assertEqual(ss.region_codes(["North America", "World", "Japan"]), ["us", "wor", "jp"])
        self.assertEqual(ss.region_codes(["Unknown Region"]), ["wor", "us", "eu", "jp"])
        self.assertEqual(ss.region_codes(None), ["wor", "us", "eu", "jp"])


class HashRomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rom = Path(self.tmp.name) / "game.sfc"
        self.rom.write_bytes(b"openbox-rom-payload")

    def test_hashes_match_reference(self):
        hashes = ss.hash_rom(self.rom)
        self.assertEqual(hashes["md5"], hashlib.md5(b"openbox-rom-payload").hexdigest())
        self.assertEqual(hashes["sha1"], hashlib.sha1(b"openbox-rom-payload").hexdigest())
        self.assertEqual(len(hashes["crc"]), 8)
        self.assertEqual(hashes["size"], 19)

    def test_rom_type(self):
        # Archives are single ROM files to the API; only disc images are "iso".
        self.assertEqual(ss.rom_type_for("game.zip"), "rom")
        self.assertEqual(ss.rom_type_for("disc.iso"), "iso")
        self.assertEqual(ss.rom_type_for("cart.sfc"), "rom")

    def test_missing_and_oversize(self):
        with self.assertRaises(ValueError):
            ss.hash_rom(Path(self.tmp.name) / "missing.sfc")
        big = Path(self.tmp.name) / "big.rom"
        with mock.patch.object(ss, "_HASH_SIZE_LIMIT", 4):
            big.write_bytes(b"123456")
            with self.assertRaises(ValueError):
                ss.hash_rom(big)


class HashConfidenceTest(unittest.TestCase):
    def test_tier_dual_when_lookups_agree(self):
        md5 = {"id": 42, "name": "Game"}
        crc = {"id": 42, "name": "Game"}
        self.assertEqual(ss.hash_tier(md5, crc), ss.HASH_TIER_DUAL)

    def test_tier_single_on_mismatch(self):
        self.assertEqual(ss.hash_tier({"id": 1}, {"id": 2}), ss.HASH_TIER_SINGLE)

    def test_tier_single_on_partial_evidence(self):
        self.assertEqual(ss.hash_tier(None, {"id": 2}), ss.HASH_TIER_SINGLE)
        self.assertEqual(ss.hash_tier({"id": 1}, None), ss.HASH_TIER_SINGLE)

    def test_tier_none_without_evidence(self):
        self.assertEqual(ss.hash_tier(None, None), ss.HASH_TIER_NONE)

    def test_auto_apply_only_at_dual(self):
        self.assertTrue(ss.auto_apply_allowed(ss.HASH_TIER_DUAL))
        for tier in (ss.HASH_TIER_SINGLE, ss.HASH_TIER_TITLE, ss.HASH_TIER_NONE, "bogus"):
            self.assertFalse(ss.auto_apply_allowed(tier))

    def _patched_match(self, lookups):
        hashes = {"md5": "m", "crc": "c", "sha1": "s"}
        return (
            mock.patch.object(ss, "hash_rom", return_value=hashes),
            mock.patch.object(ss, "hash_lookup", side_effect=lookups),
        )

    def test_confident_match_dual(self):
        hash_patch, lookup_patch = self._patched_match([{"id": 7, "name": "G"}, {"id": 7, "name": "G"}])
        with hash_patch, lookup_patch as lookup:
            metadata, tier = ss.confident_hash_match("/tmp/game.sfc")
        self.assertEqual(tier, ss.HASH_TIER_DUAL)
        self.assertEqual(metadata["id"], 7)
        kinds = [call.kwargs["hash_kind"] for call in lookup.call_args_list]
        self.assertEqual(kinds, ["md5", "crc"])
        # Each lookup carries exactly one hash kind: dual evidence, not one query.
        for call in lookup.call_args_list:
            params = call.args[1] if len(call.args) > 1 else call.kwargs.get("hashes")
            self.assertIn(call.kwargs["hash_kind"], params)

    def test_confident_match_mismatch_is_single(self):
        hash_patch, lookup_patch = self._patched_match([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}])
        with hash_patch, lookup_patch:
            metadata, tier = ss.confident_hash_match("/tmp/game.sfc")
        self.assertEqual(tier, ss.HASH_TIER_SINGLE)
        self.assertEqual(metadata["id"], 1)

    def test_confident_match_not_found(self):
        hash_patch, lookup_patch = self._patched_match([ValueError("no md5"), ValueError("no crc")])
        with hash_patch, lookup_patch:
            with self.assertRaises(ValueError):
                ss.confident_hash_match("/tmp/game.sfc")

    def test_hash_lookup_rejects_unknown_kind(self):
        with self.assertRaises(ValueError):
            ss.hash_lookup("/tmp/game.sfc", {"md5": "m", "crc": "c"}, hash_kind="sha1")


class ChooseMediaTest(unittest.TestCase):
    METADATA = {
        "media": [
            {"kind": "cover", "type": "box2D", "url": "https://ss/cover-us.png", "region": "us", "order": 1},
            {"kind": "cover", "type": "box2D", "url": "https://ss/cover-jp.png", "region": "jp", "order": 0},
            {"kind": "screenshots", "type": "ss", "url": "https://ss/shot1.png", "region": "wor", "order": 1},
            {"kind": "screenshots", "type": "ss", "url": "https://ss/shot2.png", "region": "wor", "order": 2},
        ],
    }

    def test_region_priority_picks_us_over_jp(self):
        chosen = ss.choose_media(self.METADATA, ["cover"], region_priority=["North America", "Japan"])
        self.assertEqual(chosen["cover"], "https://ss/cover-us.png")

    def test_jp_priority_flips(self):
        chosen = ss.choose_media(self.METADATA, ["cover"], region_priority=["Japan"])
        self.assertEqual(chosen["cover"], "https://ss/cover-jp.png")

    def test_screenshots_sorted_and_capped(self):
        chosen = ss.choose_media(self.METADATA, ["screenshots"], region_priority=None, limit=1)
        self.assertEqual(chosen["screenshots"], ["https://ss/shot1.png"])

    def test_unrequested_kinds_ignored(self):
        chosen = ss.choose_media(self.METADATA, ["fanart"])
        self.assertEqual(chosen, {})


class NormalizeTest(unittest.TestCase):
    def test_rating_converts_to_five_scale(self):
        # PP-167: ScreenScraper grades are out of 20 and OpenBox stores 0..5, so the
        # divisor is 4. Dividing by 20 (the IGDB `/100` conversion) turned a 16/20
        # grade into 0.8 and a perfect score into 1.0, displayed as "1 / 5".
        self.assertEqual(ss._rating({"text": "16"}), 4.0)
        self.assertEqual(ss._rating({"text": "20"}), 5.0)
        self.assertEqual(ss._rating({"text": "0"}), 0.0)
        # Out-of-range and non-finite grades are dropped, not clamped into the library.
        self.assertEqual(ss._rating({"text": "40"}), 5.0)
        self.assertIsNone(ss._rating({"text": "-4"}))
        self.assertIsNone(ss._rating({"text": "nan"}))
        self.assertIsNone(ss._rating({"text": ""}))
        self.assertIsNone(ss._rating("junk"))

    def test_normalize_jeu(self):
        payload = {"response": {"jeu": {
            "id": 1234,
            "nom": {"text": "Super Game"},
            "synopsis": {"text": "A game."},
            "year": {"text": "1991"},
            "developpeur": {"text": "Dev"},
            "editeur": {"text": "Pub"},
            "genre": {"text": "Platform"},
            "note": {"text": "20"},
            "medias": [
                {"type": "box2D", "url": "https://ss/box.png", "region": "us", "order": 1},
                {"type": "ss", "url": "https://ss/a.png", "region": "wor", "order": 1},
            ],
        }}}
        metadata = ss._normalize_jeu(payload)
        self.assertEqual(metadata["name"], "Super Game")
        self.assertEqual(metadata["rating"], 5.0)
        self.assertEqual(metadata["id"], 1234)
        kinds = {entry["kind"] for entry in metadata["media"]}
        self.assertIn("cover", kinds)
        self.assertIn("screenshots", kinds)

    def test_normalize_jeu_string_id(self):
        # api2 JSON carries ids as digit strings; they must survive so two
        # agreeing hash lookups reach the dual (auto-apply) tier.
        first = ss._normalize_jeu({"response": {"jeu": {"id": "3"}}})
        second = ss._normalize_jeu({"response": {"jeu": {"id": " 3 "}}})
        self.assertEqual(first["id"], 3)
        self.assertEqual(ss.hash_tier(first, second), ss.HASH_TIER_DUAL)
        self.assertIsNone(ss._normalize_jeu({"response": {"jeu": {"id": "abc"}}})["id"])
        self.assertIsNone(ss._normalize_jeu({"response": {"jeu": {"id": True}}})["id"])


class CacheTest(unittest.TestCase):
    def test_roundtrip_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            params = {"gameid": 1}
            self.assertIsNone(ss.cache_get(tmp, params))
            ss.cache_put(tmp, params, {"response": {"jeu": {"id": 1}}})
            self.assertEqual(ss.cache_get(tmp, params), {"response": {"jeu": {"id": 1}}})
            path = Path(tmp) / "screenscraper"
            entry = next(path.iterdir())
            os.utime(entry, (0, 0))
            self.assertIsNone(ss.cache_get(tmp, params))

    def test_cache_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ss.cache_size(tmp), 0)
            ss.cache_put(tmp, {"a": 1}, {"x": 1})
            ss.cache_put(tmp, {"b": 2}, {"y": 2})
            self.assertEqual(ss.cache_size(tmp), 2)


CREDENTIAL_ENV = {
    "SCREENSCRAPER_USER": "user1", "SCREENSCRAPER_PASSWORD": "pass1",
    "SCREENSCRAPER_DEV_ID": "dev1", "SCREENSCRAPER_DEV_PASSWORD": "devpw1",
}
DEV_REFUSAL = "Erreur de login : Vérifier vos identifiants développeur !"


class RequestTest(unittest.TestCase):
    def _raw_response(self, body):
        response = mock.Mock()
        response.headers = {}
        chunks = [body, b""]
        response.read = lambda max_bytes=None: chunks.pop(0) if chunks else b""
        response.__enter__ = mock.Mock(return_value=response)
        response.__exit__ = mock.Mock(return_value=False)
        return response

    def _fake_response(self, payload):
        return self._raw_response(json.dumps(payload).encode())

    def test_ss_request_success_and_params(self):
        payload = {"response": {"jeux": []}}
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", return_value=self._fake_response(payload)) as opener:
            result = ss.ss_request("jeuRecherche.php", {"recherche": "zelda", "systemeid": ""})
        self.assertEqual(result, payload)
        url = opener.call_args[0][0].full_url
        self.assertIn("jeuRecherche.php", url)
        query = parse_qs(urlsplit(url).query)
        # The parameter names are the ones the ScreenScraper API docs define.
        self.assertEqual(query["ssid"], ["user1"])
        self.assertEqual(query["sspassword"], ["pass1"])
        self.assertEqual(query["devid"], ["dev1"])
        self.assertEqual(query["devpassword"], ["devpw1"])
        self.assertEqual(query["softname"], [f"OpenBox-{VERSION}"])
        self.assertEqual(query["output"], ["json"])
        self.assertEqual(query["recherche"], ["zelda"])
        self.assertNotIn("user", query)
        self.assertNotIn("systemeid", url)
        self.assertEqual(opener.call_args[0][0].get_header("User-agent"), f"OpenBox/{VERSION}")

    def test_ss_request_non_retryable_error_raises(self):
        from urllib.error import HTTPError

        refusal = HTTPError("u", 403, "no", None, io.BytesIO(b""))
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", side_effect=refusal) as opener, \
             mock.patch.object(ss.time, "sleep"):
            with self.assertRaises(ValueError):
                ss.ss_request("jeuInfos.php", {"gameid": 1})
        self.assertEqual(opener.call_count, 1)

    def test_ss_request_retries_then_succeeds(self):
        from urllib.error import HTTPError

        payload = {"response": {"jeu": {"id": 5}}}
        responses = [HTTPError("u", 503, "busy", None, io.BytesIO(b"")), self._fake_response(payload)]
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", side_effect=responses), \
             mock.patch.object(ss.time, "sleep"):
            self.assertEqual(ss.ss_request("jeuInfos.php", {"gameid": 5}), payload)

    def test_ss_request_http_error_carries_server_reason(self):
        from urllib.error import HTTPError

        refusal = HTTPError("u", 403, "Forbidden", None, io.BytesIO(DEV_REFUSAL.encode()))
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", side_effect=refusal), \
             mock.patch.object(ss.time, "sleep"):
            with self.assertRaises(ValueError) as caught:
                ss.ss_request("jeuInfos.php", {"gameid": 1})
        self.assertEqual(
            str(caught.exception),
            f"ScreenScraper request failed: HTTP Error 403: Forbidden ({DEV_REFUSAL})",
        )

    def test_ss_request_http_error_survives_unreadable_body(self):
        from urllib.error import HTTPError

        class UnreadableBody(io.BytesIO):
            def read(self, *args):
                raise OSError("connection reset")

        refusal = HTTPError("u", 403, "Forbidden", None, UnreadableBody(b""))
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", side_effect=refusal), \
             mock.patch.object(ss.time, "sleep"):
            with self.assertRaises(ValueError) as caught:
                ss.ss_request("jeuInfos.php", {"gameid": 1})
        self.assertEqual(str(caught.exception), "ScreenScraper request failed: HTTP Error 403: Forbidden")

    def test_ss_request_plain_text_refusal_is_not_retried(self):
        # ScreenScraper sends refusals as plain text with a 200 status; retrying cannot help.
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", return_value=self._raw_response(DEV_REFUSAL.encode())) as opener, \
             mock.patch.object(ss.time, "sleep"):
            with self.assertRaises(ValueError) as caught:
                ss.ss_request("jeuRecherche.php", {"recherche": "zelda"})
        self.assertEqual(str(caught.exception), f"ScreenScraper request failed: {DEV_REFUSAL}")
        self.assertEqual(opener.call_count, 1)

    def test_ss_request_empty_body_is_an_error(self):
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), \
             mock.patch.object(ss, "urlopen", return_value=self._raw_response(b"  ")), \
             mock.patch.object(ss.time, "sleep"):
            with self.assertRaises(ValueError) as caught:
                ss.ss_request("jeuInfos.php", {"gameid": 1})
        self.assertIn("empty response", str(caught.exception))

    def test_game_info_by_id_and_cache(self):
        payload = {"response": {"jeu": {"id": 9, "nom": {"text": "Cached Game"}}}}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(ss, "ss_request", return_value=payload) as request:
            first = ss.game_info(9, system_id=4, cache_dir=tmp)
            second = ss.game_info(9, system_id=4, cache_dir=tmp)
        request.assert_called_once()
        self.assertEqual(first["name"], "Cached Game")
        self.assertEqual(second["name"], "Cached Game")

    def test_game_info_by_rom_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            rom = Path(tmp) / "g.sfc"
            rom.write_bytes(b"payload")
            with mock.patch.object(ss, "ss_request", return_value={"response": {"jeu": {"id": 3}}}) as request:
                metadata = ss.game_info(rom_path=rom, system_id=4)
        params = request.call_args[0][1]
        payload = b"payload"
        self.assertEqual(params["romtype"], "rom")
        self.assertEqual(params["romnom"], "g.sfc")
        self.assertEqual(params["romtaille"], len(payload))
        self.assertEqual(params["md5"], hashlib.md5(payload).hexdigest().upper())
        self.assertEqual(params["sha1"], hashlib.sha1(payload).hexdigest().upper())
        self.assertEqual(params["crc"], f"{zlib.crc32(payload):08X}")
        self.assertNotIn("rommd5", params)
        self.assertEqual(params["systemeid"], 4)
        self.assertEqual(metadata["id"], 3)

    def test_game_info_rejects_missing_args_and_empty(self):
        with self.assertRaises(ValueError):
            ss.game_info()
        with mock.patch.object(ss, "ss_request", return_value={"response": {}}):
            with self.assertRaises(ValueError):
                ss.game_info(1)

    def test_user_info_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(ss, "ss_request", return_value={"response": {"ssuser": {}}}) as request:
            ss.user_info(cache_dir=tmp)
            ss.user_info(cache_dir=tmp)
        request.assert_called_once_with("ssuserInfos.php", {})

    def test_apply_to_game_fields(self):
        game = {"name": "Old"}
        metadata = {"id": 5, "name": "New", "description": "Desc", "year": "", "rating": 0.9}
        ss.apply_to_game(game, metadata, fields=("name", "description", "year"))
        self.assertEqual(game["name"], "New")
        self.assertEqual(game["description"], "Desc")
        self.assertNotIn("year", game)
        self.assertEqual(game["screenscraper_id"], 5)
        with self.assertRaises(ValueError):
            ss.apply_to_game("junk", metadata)

    def test_search_games_parses_response(self):
        payload = {"response": {"jeux": [
            {"id": 7, "name": "Alpha", "systemid": 4, "systemname": "Super Nintendo", "year": "1991"},
            "junk",
            {"id": 8, "name": "Beta", "systemid": 3, "systemname": "NES", "year": "1986"},
        ]}}
        with mock.patch.object(ss, "ss_request", return_value=payload) as request:
            results = ss.search_games("alpha", system_id=4, limit=5)
        request.assert_called_once()
        self.assertEqual(results[0]["id"], 7)
        self.assertEqual(len(results), 2)

    def test_search_games_empty_query(self):
        self.assertEqual(ss.search_games("   "), [])

    def test_clean_media_url(self):
        self.assertEqual(ss.clean_media_url("https://media.ss/img.png"), "https://media.ss/img.png")
        self.assertEqual(ss.clean_media_url("http://media.ss/img.png"), "")
        self.assertEqual(ss.clean_media_url("javascript:alert(1)"), "")
        self.assertEqual(ss.clean_media_url(""), "")

    def test_credentials_require_env(self):
        with mock.patch.dict(os.environ, {}, clear=True), _no_env_load():
            with self.assertRaises(ValueError):
                ss.credentials()

    def test_credentials_read_openbox_aliases(self):
        env = {
            "OPENBOX_SCREENSCRAPER_USER": "alias-user",
            "OPENBOX_SCREENSCRAPER_PASSWORD": "alias-pass",
            "OPENBOX_SCREENSCRAPER_DEV_ID": "alias-dev",
            "OPENBOX_SCREENSCRAPER_DEV_PASSWORD": "alias-devpass",
        }
        with mock.patch.dict(os.environ, env, clear=True), _no_env_load():
            self.assertEqual(
                ss.credentials(),
                ("alias-user", "alias-pass", "alias-dev", "alias-devpass"),
            )
            self.assertTrue(ss.is_configured())

    def test_bare_names_win_over_aliases(self):
        env = {
            "SCREENSCRAPER_USER": "bare-user",
            "SCREENSCRAPER_PASSWORD": "bare-pass",
            "SCREENSCRAPER_DEV_ID": "bare-dev",
            "SCREENSCRAPER_DEV_PASSWORD": "bare-devpass",
            "OPENBOX_SCREENSCRAPER_USER": "alias-user",
            "OPENBOX_SCREENSCRAPER_PASSWORD": "alias-pass",
            "OPENBOX_SCREENSCRAPER_DEV_ID": "alias-dev",
            "OPENBOX_SCREENSCRAPER_DEV_PASSWORD": "alias-devpass",
        }
        with mock.patch.dict(os.environ, env, clear=True), _no_env_load():
            self.assertEqual(
                ss.credentials(),
                ("bare-user", "bare-pass", "bare-dev", "bare-devpass"),
            )

    def test_alias_user_without_password_still_raises(self):
        env = {"OPENBOX_SCREENSCRAPER_USER": "alias-user"}
        with mock.patch.dict(os.environ, env, clear=True), _no_env_load():
            with self.assertRaises(ValueError):
                ss.credentials()

    def test_is_configured(self):
        with mock.patch.dict(os.environ, CREDENTIAL_ENV, clear=True), _no_env_load():
            self.assertTrue(ss.is_configured())
        with mock.patch.dict(os.environ, {}, clear=True), _no_env_load():
            self.assertFalse(ss.is_configured())

    def test_developer_pair_is_required(self):
        env = {"SCREENSCRAPER_USER": "u", "SCREENSCRAPER_PASSWORD": "p"}
        with mock.patch.dict(os.environ, env, clear=True), _no_env_load():
            with self.assertRaises(ValueError) as caught:
                ss.credentials()
            self.assertIn("SCREENSCRAPER_DEV_ID", str(caught.exception))
            self.assertFalse(ss.is_configured())

    def test_rom_type_is_one_of_the_documented_values(self):
        self.assertEqual(ss.rom_type_for("Game.zip"), "rom")
        self.assertEqual(ss.rom_type_for("Game.7z"), "rom")
        self.assertEqual(ss.rom_type_for("Game.chd"), "rom")
        self.assertEqual(ss.rom_type_for("Disc.ISO"), "iso")
        self.assertEqual(ss.rom_type_for("Disc.gcm"), "iso")


SCREENSCRAPER_HANDLER_PAYLOAD = {"response": {"ssuser": {"quota": {"requeststoday": 5}}}}


class ScreenScraperHandlerTest(unittest.TestCase):
    def handler(self):
        import web_app
        h = web_app.Handler.__new__(web_app.Handler)
        h.responses = []
        h.send_json = lambda status, payload: h.responses.append((status, payload))
        return h

    def test_status_unconfigured(self):
        import handlers.screenscraper as handler_module
        with mock.patch.object(handler_module, "is_configured", return_value=False), \
             mock.patch.object(handler_module, "cache_size", return_value=0):
            h = self.handler()
            h._api_get_api_v2_screenscraper_status(None)
        self.assertEqual(h.responses[0][0], 200)
        self.assertEqual(h.responses[0][1], {"configured": False, "cache_entries": 0})

    def test_search_route(self):
        import handlers.screenscraper as handler_module
        with mock.patch.object(handler_module, "search_games", return_value=[{"id": 1, "name": "X"}]) as search:
            h = self.handler()
            h._api_get_api_v2_screenscraper_search(type("P", (), {"query": "q=x&platform=SNES"})())
        search.assert_called_once_with("x", system_id=4)
        self.assertEqual(h.responses[0][0], 200)
        self.assertEqual(h.responses[0][1]["results"][0]["name"], "X")

    def test_info_route_bad_request(self):
        from api_errors import BadRequest

        import handlers.screenscraper as handler_module
        with mock.patch.object(handler_module, "game_info", side_effect=ValueError("not found")):
            h = self.handler()
            with self.assertRaises(BadRequest):
                h._api_post_api_v2_screenscraper_info({})

    def test_apply_job_roundtrip(self):
        import handlers.screenscraper as handler_module
        from pkg.parity.parity_export import approved_export_file  # noqa: F401  (import sanity)

        game = {"game_id": "game-a", "name": "Alpha", "platform": "SNES", "path": "/tmp/rom.sfc"}
        state = {"games": [game], "settings": {"region_priority": ["Japan"]}}
        metadata = {"id": 9, "name": "Alpha Remapped", "media": []}

        with tempfile.TemporaryDirectory() as tmp:
            media_root = Path(tmp)
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "game_from_payload", side_effect=lambda state_, payload_: game), \
                 mock.patch.object(handler_module, "game_info", return_value=metadata) as info, \
                 mock.patch.object(handler_module, "choose_media", return_value={"cover": "https://ss/c.png"}), \
                 mock.patch.object(handler_module, "clean_media_url", side_effect=lambda url: url), \
                 mock.patch.object(handler_module, "download_bytes", return_value=str(media_root / "cover.jpg")) as download, \
                 mock.patch.object(handler_module, "transact_state", side_effect=lambda mutate: (None, mutate(state))) as transact, \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_apply({"id": "game-a", "scraper_id": 9, "media": ["cover"]})
            self.assertEqual(h.responses[0][0], 202)
            info.assert_called_once()
            download.assert_called_once()
            transact.assert_called_once()
            self.assertEqual(game.get("cover"), str(media_root / "cover.jpg"))

    def test_apply_only_writes_allowlisted_metadata_fields(self):
        """PC-123: an arbitrary client field name was copied onto the game record."""
        import handlers.screenscraper as handler_module

        game = {"game_id": "game-a", "name": "Alpha", "platform": "SNES", "path": "/tmp/rom.sfc"}
        state = {"games": [game], "settings": {}}
        metadata = {"id": 9, "name": "Alpha Remapped", "region": "Japan", "players": "2", "media": []}

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "game_from_payload", side_effect=lambda state_, payload_: game), \
                 mock.patch.object(handler_module, "game_info", return_value=metadata), \
                 mock.patch.object(handler_module, "choose_media", return_value={}), \
                 mock.patch.object(handler_module, "transact_state", side_effect=lambda mutate: (None, mutate(state))), \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()), \
                 mock.patch.object(handler_module, "DATA", Path(tmp) / "library.json"):
                h = self.handler()
                h._api_post_api_v2_screenscraper_apply(
                    {
                        "id": "game-a",
                        "scraper_id": 9,
                        "fields": ["media", "id", "game_id", "region", "players"],
                    }
                )
        self.assertEqual(game["name"], "Alpha", "name was not requested")
        self.assertEqual(game["players"], "2")
        self.assertNotIn("media", game)
        self.assertNotIn("region", game)
        self.assertEqual(game["game_id"], "game-a")
        self.assertNotEqual(game.get("id"), 9)

    def test_apply_uses_exact_media_url(self):
        """Thumbnail chooser: media_urls overrides the choose_media top pick."""
        import handlers.screenscraper as handler_module

        game = {"game_id": "game-a", "name": "Alpha", "platform": "SNES", "path": "/tmp/rom.sfc"}
        state = {"games": [game], "settings": {"region_priority": ["Japan"]}}
        metadata = {"id": 9, "name": "Alpha", "media": [
            {"kind": "cover", "url": "https://ss/top.png", "order": 0},
            {"kind": "cover", "url": "https://ss/exact.png", "order": 1},
        ]}

        with tempfile.TemporaryDirectory() as tmp:
            media_root = Path(tmp)
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "game_from_payload", side_effect=lambda state_, payload_: game), \
                 mock.patch.object(handler_module, "game_info", return_value=metadata), \
                 mock.patch.object(handler_module, "choose_media", return_value={"cover": "https://ss/top.png"}), \
                 mock.patch.object(handler_module, "clean_media_url", side_effect=lambda url: url), \
                 mock.patch.object(handler_module, "download_bytes", return_value=str(media_root / "cover.jpg")) as download, \
                 mock.patch.object(handler_module, "transact_state", side_effect=lambda mutate: (None, mutate(state))), \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_apply({
                    "id": "game-a", "scraper_id": 9, "media": ["cover"],
                    "media_urls": {"cover": "https://ss/exact.png"},
                })
            self.assertEqual(h.responses[0][0], 202)
            download.assert_called_once()
            self.assertEqual(download.call_args[0][0], "https://ss/exact.png")
            self.assertEqual(game.get("cover"), str(media_root / "cover.jpg"))

    def test_apply_rejects_url_outside_provider_media(self):
        """Trust boundary: syntactically valid URL absent from the provider's
        media for the chosen game id is dropped; the top pick wins instead."""
        import handlers.screenscraper as handler_module

        game = {"game_id": "game-a", "name": "Alpha", "platform": "SNES", "path": "/tmp/rom.sfc"}
        state = {"games": [game], "settings": {"region_priority": ["Japan"]}}
        metadata = {"id": 9, "name": "Alpha", "media": [
            {"kind": "cover", "url": "https://ss/top.png", "order": 0},
        ]}

        with tempfile.TemporaryDirectory() as tmp:
            media_root = Path(tmp)
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "game_from_payload", side_effect=lambda state_, payload_: game), \
                 mock.patch.object(handler_module, "game_info", return_value=metadata), \
                 mock.patch.object(handler_module, "choose_media", return_value={"cover": "https://ss/top.png"}), \
                 mock.patch.object(handler_module, "clean_media_url", side_effect=lambda url: url), \
                 mock.patch.object(handler_module, "download_bytes", return_value=str(media_root / "cover.jpg")) as download, \
                 mock.patch.object(handler_module, "transact_state", side_effect=lambda mutate: (None, mutate(state))), \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_apply({
                    "id": "game-a", "scraper_id": 9, "media": ["cover"],
                    "media_urls": {"cover": "https://attacker.example/evil.png"},
                })
            self.assertEqual(h.responses[0][0], 202)
            download.assert_called_once()
            self.assertEqual(download.call_args[0][0], "https://ss/top.png")

    def test_test_route_reports_connection(self):
        with mock.patch.object(ss, "user_info", return_value={"response": {"ssuser": {"quota": {"requeststoday": 5}}}}):
            h = self.handler()
            h._api_post_api_v2_screenscraper_test({})
        self.assertEqual(h.responses[0][0], 200)
        self.assertTrue(h.responses[0][1]["ok"])

    def test_match_job_reports_statuses(self):
        import handlers.screenscraper as handler_module

        with tempfile.TemporaryDirectory() as tmp:
            rom = Path(tmp) / "b.sfc"
            rom.write_bytes(b"rom-bytes")
            games = [
                {"game_id": "game-a", "name": "NoRom", "platform": "SNES", "path": ""},
                {"game_id": "game-b", "name": "Matched", "platform": "SNES", "path": str(rom)},
                {"game_id": "game-c", "name": "Broken", "platform": "SNES", "path": str(rom)},
            ]
            state = {"games": games, "settings": {}}
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "confident_hash_match", side_effect=[({"id": 12, "name": "Match"}, "dual"), ValueError("rate limited")]), \
                 mock.patch.object(handler_module, "search_games", return_value=[]), \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_match({"ids": ["game-a", "game-b", "game-c"]})
        self.assertEqual(h.responses[0][0], 202)
        result = self.last_job["result"]
        self.assertEqual(result["matches"][0]["status"], "no_rom")
        self.assertEqual(result["matches"][1]["status"], "matched")
        self.assertEqual(result["matches"][1]["matched_by"], "hash")
        self.assertEqual(result["matches"][1]["confidence"], "dual")
        self.assertNotIn("applied", result["matches"][1])
        self.assertEqual(result["matches"][2]["status"], "not_found")

    def test_match_job_title_fallback_on_hash_mismatch(self):
        import handlers.screenscraper as handler_module

        with tempfile.TemporaryDirectory() as tmp:
            rom = Path(tmp) / "c.sfc"
            rom.write_bytes(b"rom-bytes")
            games = [{"game_id": "game-d", "name": "Conflict", "platform": "SNES", "path": str(rom)}]
            state = {"games": games, "settings": {}}
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "confident_hash_match", return_value=({"id": 1, "name": "Hash Hit"}, "single")), \
                 mock.patch.object(handler_module, "search_games", return_value=[{"id": 2, "name": "Title Hit"}]), \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_match({"ids": ["game-d"], "apply_confident": True})
        result = self.last_job["result"]
        entry = result["matches"][0]
        # Hash mismatch falls through to title; title is review-only, never applied.
        self.assertEqual(entry["status"], "matched")
        self.assertEqual(entry["matched_by"], "title")
        self.assertEqual(entry["confidence"], "title")
        self.assertEqual(entry["scraper_id"], 2)
        self.assertNotIn("applied", entry)

    def test_match_job_apply_confident_applies_only_dual(self):
        import handlers.screenscraper as handler_module

        with tempfile.TemporaryDirectory() as tmp:
            rom = Path(tmp) / "d.sfc"
            rom.write_bytes(b"rom-bytes")
            game = {"game_id": "game-e", "name": "Dual", "platform": "SNES", "path": str(rom)}
            state = {"games": [game], "settings": {}}
            metadata = {"id": 21, "name": "Dual Hit", "media": []}
            with mock.patch.object(handler_module, "load_state", return_value=state), \
                 mock.patch.object(handler_module, "game_from_payload", side_effect=lambda state_, payload_: game), \
                 mock.patch.object(handler_module, "confident_hash_match", return_value=(metadata, "dual")), \
                 mock.patch.object(handler_module, "transact_state", side_effect=lambda mutate: (None, mutate(state))) as transact, \
                 mock.patch.object(handler_module, "JOB_MANAGER", self.job_manager()):
                h = self.handler()
                h._api_post_api_v2_screenscraper_match({"ids": ["game-e"], "apply_confident": True})
        result = self.last_job["result"]
        entry = result["matches"][0]
        self.assertTrue(entry.get("applied"))
        transact.assert_called_once()
        self.assertEqual(game.get("screenscraper_id"), 21)
        self.assertEqual(game.get("matched_by"), "hash")
        self.assertEqual(game.get("match_confidence"), "dual")

    def job_manager(self):
        captured = {}

        class FakeJobManager:
            def submit(self, name, worker, **kwargs):
                captured["name"] = name
                captured["result"] = worker(None)
                return {"job_id": "job-ss"}

        self.last_job = captured
        return FakeJobManager()

    def _ext_for_test(self):
        from handlers.screenscraper import _ext_for
        self.assertEqual(_ext_for("https://x/a.png", ".jpg"), ".png")
        self.assertEqual(_ext_for("https://x/video", ".mp4"), ".mp4")


if __name__ == "__main__":
    unittest.main(verbosity=2)
