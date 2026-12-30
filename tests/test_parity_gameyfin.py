#!/usr/bin/env python3
"""Gameyfin and save-tool integration tests."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from api_errors import BadRequest
from handlers import data as data_handlers
from pkg.parity.parity_gameyfin import (
    DEFAULT_PROVIDER,
    GameyfinClient,
    GameyfinError,
    GameyfinPasswordRequired,
    catalog_gameyfin,
    game_from_gameyfin,
    gameyfin_settings,
    gameyfin_test_settings,
    install_gameyfin_game,
    normalize_base_url,
    test_gameyfin_connection,
    uninstall_gameyfin_game,
    validate_gameyfin_id,
)
from pkg.parity.parity_save_tools import run_ludusavi, save_tool_status
from pkg.parity.parity_storefront import catalog_entries_to_games, storefront_catalog


class FakeResponse(io.BytesIO):
    def __init__(self, payload, headers=None):
        if isinstance(payload, str):
            payload = payload.encode()
        elif not isinstance(payload, (bytes, bytearray)):
            payload = json.dumps(payload).encode()
        super().__init__(payload)
        self.headers = headers or {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class GameyfinTests(unittest.TestCase):
    def test_ids_are_decimal_and_bounded(self):
        self.assertEqual(validate_gameyfin_id("00042"), "42")
        for value in ("", "-1", "1/../2", "abc", "9" * 21):
            with self.assertRaises(GameyfinError):
                validate_gameyfin_id(value)

    def test_non_loopback_gameyfin_requires_https(self):
        with self.assertRaises(GameyfinError):
            normalize_base_url("http://gameyfin.example")
        self.assertEqual(normalize_base_url("http://127.0.0.1:8080"), "http://127.0.0.1:8080")
        with mock.patch.dict(os.environ, {"OPENBOX_ALLOW_HTTP_GAMEYFIN": "1"}):
            self.assertEqual(normalize_base_url("http://gameyfin.example"), "http://gameyfin.example")

    def test_redirect_and_absolute_request_must_stay_on_origin(self):
        class RedirectedResponse(FakeResponse):
            def geturl(self):
                return "https://attacker.example/payload"

        class Opener:
            def open(self, request, timeout=0):
                return RedirectedResponse(b"{}")

        client = GameyfinClient("https://gameyfin.example", opener=Opener())
        with self.assertRaises(GameyfinError):
            client.request("GET", "/connect/GameEndpoint/getAll")
        with self.assertRaises(GameyfinError):
            client.request("GET", "https://attacker.example/steal")

    def test_download_checksum_mismatch_does_not_publish_file(self):
        payload = b"trusted bytes"

        class Opener:
            def open(self, request, timeout=0):
                return FakeResponse(payload, {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(payload)),
                    "X-Checksum-SHA256": "0" * 64,
                })

        with tempfile.TemporaryDirectory() as directory:
            client = GameyfinClient("https://gameyfin.example", opener=Opener())
            with self.assertRaises(GameyfinError):
                client.download_game("42", DEFAULT_PROVIDER, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_raw_request_returns_open_response(self):
        class Opener:
            def open(self, request, timeout=0):
                return FakeResponse(b"{\"ok\":true}")

        client = GameyfinClient("https://gameyfin.local", opener=Opener())
        response = client.request("POST", "/login", data=b"user=x", raw=True)
        self.assertFalse(response.closed, "raw responses must reach the caller open")
        with response:
            pass
        self.assertTrue(response.closed)

    def test_game_from_record_marks_uninstalled(self):
        with tempfile.TemporaryDirectory() as directory:
            game = game_from_gameyfin(
                {"id": 42, "title": "Demo Quest", "platforms": ["PC"], "summary": "A test"},
                directory,
                DEFAULT_PROVIDER,
            )
            self.assertEqual(game["gameyfin_id"], "42")
            self.assertFalse(game["store_installed"])
            self.assertTrue(game["owned"])

    def test_catalog_and_install_uninstall(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {
                "gameyfin_url": "https://gameyfin.local",
                "gameyfin_username": "testuser",
                "gameyfin_password": "secret",
                "gameyfin_install_dir": directory,
                "gameyfin_provider": DEFAULT_PROVIDER,
            }
            records = [{"id": 7, "title": "Nebula Runner", "platforms": ["LINUX"], "summary": "space"}]

            class Client(GameyfinClient):
                def __init__(self):
                    super().__init__(settings["gameyfin_url"], settings["gameyfin_username"], settings["gameyfin_password"])
                    self._logged_in = True

                def list_games(self):
                    return records

                def list_providers(self):
                    return [{"key": DEFAULT_PROVIDER, "name": "Direct Download", "priority": 1}]

                def download_game(self, game_id, provider, destination):
                    destination = Path(destination)
                    destination.mkdir(parents=True, exist_ok=True)
                    target = destination / "NebulaRunner.zip"
                    target.write_bytes(b"fake-rom")
                    return target

            catalog, providers = catalog_gameyfin(settings, client=Client())
            self.assertEqual(len(catalog), 1)
            self.assertEqual(providers[0]["key"], DEFAULT_PROVIDER)
            games = catalog_entries_to_games(catalog)
            self.assertEqual(games[0]["source"], "Gameyfin")
            installed = install_gameyfin_game(settings, 7, client=Client())
            self.assertTrue(installed["store_installed"])
            self.assertTrue(Path(installed["path"]).exists())
            result = uninstall_gameyfin_game(installed, directory)
            self.assertFalse(installed["store_installed"])
            self.assertTrue(result["removed"])

    def test_list_providers_ignores_non_dicts(self):
        class Client(GameyfinClient):
            def __init__(self):
                super().__init__("https://gameyfin.local")
                self._logged_in = True

            def connect(self, endpoint, method, payload=None):
                if endpoint == "DownloadProviderEndpoint":
                    return ["bad", 12, {"key": "ok-provider", "name": "OK"}]
                return []

        providers = Client().list_providers()
        self.assertEqual(providers, [{"key": "ok-provider", "name": "OK"}])

    def test_install_keeps_existing_files_on_download_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = {
                "gameyfin_url": "https://gameyfin.local",
                "gameyfin_install_dir": directory,
                "gameyfin_provider": DEFAULT_PROVIDER,
            }
            records = [{"id": 9, "title": "Keep Saves", "platforms": ["PC"]}]
            install_dir = Path(directory) / "keep-saves"
            install_dir.mkdir()
            save_file = install_dir / "save.dat"
            save_file.write_text("precious", encoding="utf-8")

            class Client(GameyfinClient):
                def __init__(self):
                    super().__init__(settings["gameyfin_url"])
                    self._logged_in = True

                def list_games(self):
                    return records

                def download_game(self, game_id, provider, destination):
                    raise GameyfinError("download failed")

            with self.assertRaises(GameyfinError):
                install_gameyfin_game(settings, 9, client=Client())
            self.assertTrue(save_file.exists())
            self.assertEqual(save_file.read_text(encoding="utf-8"), "precious")

    def test_storefront_rejects_unknown(self):
        with self.assertRaises(ValueError):
            storefront_catalog("nope")

    def test_auto_import_reads_boolean_and_object_configs(self):
        self.assertFalse(gameyfin_settings({"storefront_auto_import": {"gameyfin": False}})["auto_import"])
        self.assertTrue(gameyfin_settings({"storefront_auto_import": {"gameyfin": {"enabled": True}}})["auto_import"])
        self.assertFalse(gameyfin_settings({"storefront_auto_import": {"gameyfin": {"enabled": False, "platform": "PC"}}})["auto_import"])


class GameyfinTestRequestTests(unittest.TestCase):
    """A `/test` request must never forward the saved password to a new server."""

    def stored(self):
        return {
            "gameyfin_url": "https://gameyfin.local",
            "gameyfin_username": "testuser",
            "gameyfin_password": "stored-secret",
        }

    def test_new_url_without_a_password_is_rejected(self):
        with self.assertRaises(GameyfinPasswordRequired) as raised:
            gameyfin_test_settings(self.stored(), {"gameyfin_url": "https://attacker.example"})
        self.assertNotIn("stored-secret", str(raised.exception))
        self.assertIn("Re-enter the Gameyfin password", str(raised.exception))

    def test_new_account_without_a_password_is_rejected(self):
        with self.assertRaises(GameyfinPasswordRequired):
            gameyfin_test_settings(self.stored(), {
                "gameyfin_url": "https://gameyfin.local",
                "gameyfin_username": "someone-else",
            })

    def test_saved_url_still_reuses_the_stored_password(self):
        merged = gameyfin_test_settings(self.stored(), {
            "gameyfin_url": "https://gameyfin.local/",
            "gameyfin_username": "testuser",
            "gameyfin_password": "",
        })
        self.assertEqual(merged["gameyfin_password"], "stored-secret")

        class Client:
            def list_games(self):
                return [1, 2, 3]

            def list_providers(self):
                return [{"key": "provider"}]

        self.assertEqual(
            test_gameyfin_connection(merged, client=Client()),
            {"ok": True, "games": 3, "providers": [{"key": "provider"}]},
        )

    def test_a_typed_password_unlocks_a_new_url(self):
        merged = gameyfin_test_settings(self.stored(), {
            "gameyfin_url": "https://other.example",
            "gameyfin_password": "typed-now",
        })
        self.assertEqual(merged["gameyfin_password"], "typed-now")
        self.assertEqual(merged["gameyfin_url"], "https://other.example")

    def test_only_connection_fields_may_be_overridden(self):
        merged = gameyfin_test_settings(self.stored(), {
            "gameyfin_url": "https://gameyfin.local/",
            "gameyfin_password": "tested",
            "gameyfin_install_dir": "/tmp/attacker-chosen",
            "cloud_folder": "/tmp/elsewhere",
            "unrelated": {"nested": True},
        })
        self.assertEqual(merged["gameyfin_password"], "tested")
        self.assertEqual(merged["gameyfin_username"], "testuser")
        self.assertNotIn("gameyfin_install_dir", merged)
        self.assertNotIn("cloud_folder", merged)
        self.assertNotIn("unrelated", merged)

    def test_route_rejects_a_new_url_without_sending_the_stored_password(self):
        class Handler:
            def __init__(self):
                self.responses = []

            def send_json(self, status, payload):
                self.responses.append((status, payload))

        handler = Handler()
        contacted = []
        with mock.patch.object(data_handlers, "load_state", return_value={"settings": self.stored()}), \
                mock.patch.object(data_handlers, "test_gameyfin_connection", side_effect=contacted.append):
            with self.assertRaises(BadRequest) as raised:
                data_handlers.DataHandlers.test_gameyfin(handler, {"gameyfin_url": "https://attacker.example"})
        self.assertEqual(contacted, [], "no login may be attempted for a foreign URL")
        self.assertEqual(raised.exception.status, 400)
        self.assertEqual(raised.exception.code, "GAMEYFIN_PASSWORD_REQUIRED")
        self.assertNotIn("stored-secret", raised.exception.message)
        self.assertEqual(handler.responses, [])

    def test_route_tests_the_saved_url_with_the_stored_password(self):
        class Handler:
            def __init__(self):
                self.responses = []

            def send_json(self, status, payload):
                self.responses.append((status, payload))

        handler = Handler()
        contacted = []
        result = {"ok": True, "games": 2, "providers": []}
        with mock.patch.object(data_handlers, "load_state", return_value={"settings": self.stored()}), \
                mock.patch.object(data_handlers, "test_gameyfin_connection", side_effect=lambda settings: contacted.append(settings) or result):
            data_handlers.DataHandlers.test_gameyfin(handler, {
                "gameyfin_url": "https://gameyfin.local",
                "gameyfin_username": "testuser",
                "gameyfin_password": "",
            })
        self.assertEqual(contacted[0]["gameyfin_password"], "stored-secret")
        self.assertEqual(handler.responses, [(200, result)])


class SaveToolTests(unittest.TestCase):
    def test_status_and_ludusavi_command(self):
        status = save_tool_status(which=lambda name: "/usr/bin/ludusavi" if name == "ludusavi" else None)
        self.assertTrue(status["ludusavi"])
        self.assertFalse(status["hoard"])

        def run(command, **kwargs):
            self.assertIn("--api", command)
            self.assertIn("--force", command)
            return mock.Mock(returncode=0, stdout='{"overall":{"processedGames":1}}', stderr="")

        result = run_ludusavi("backup", game_name="Demo", which=lambda name: "/usr/bin/ludusavi", run=run)
        self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
