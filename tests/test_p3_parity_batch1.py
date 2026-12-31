#!/usr/bin/env python3
"""Regression tests for the Python-parity P3 batch: PP-233 .. PP-252.

Each class names the finding it covers so a failure points straight at the
behaviour the audit reported.
"""

import copy
import json
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import pkg.parity  # noqa: E402,F401
from pkg.parity import parity_discovery  # noqa: E402
from pkg.parity import parity_emulator_defs as defs  # noqa: E402
from pkg.parity import parity_import  # noqa: E402
from pkg.parity import parity_import_policy as policy  # noqa: E402
from pkg.parity import parity_integration_tokens as tokens  # noqa: E402
from pkg.parity import parity_integrations  # noqa: E402
from pkg.parity import parity_legacy_import as legacy  # noqa: E402
from pkg.parity import parity_library_health as health  # noqa: E402
from pkg.parity import parity_obs_bridge as obs  # noqa: E402
from pkg.parity import parity_plugin_storefront as storefront  # noqa: E402
from pkg.parity import parity_repair  # noqa: E402
from pkg.parity import parity_save_vault as vault  # noqa: E402
from pkg.parity import parity_saves  # noqa: E402
from pkg.parity import parity_screenscraper as ss  # noqa: E402
from pkg.parity import parity_setup_preview as preview  # noqa: E402
from pkg.parity import parity_steam_achievements as achievements  # noqa: E402
from pkg.parity import parity_steamgrid as sgdb  # noqa: E402
from pkg.parity import parity_storefront_windows as winstore  # noqa: E402
from pkg.parity import parity_time_machine as tm  # noqa: E402


class CleanTokensTests(unittest.TestCase):
    """PP-233: a rejected token must not look saved."""

    def test_strict_mode_raises_instead_of_dropping(self):
        with self.assertRaises(ValueError):
            tokens.clean_tokens({"igdb": "bad\ntoken"}, strict=True)
        with self.assertRaises(ValueError):
            tokens.clean_tokens({"unknown-provider": "x"}, strict=True)

    def test_tolerant_default_still_used_for_legacy_state(self):
        self.assertEqual(
            tokens.clean_tokens({"igdb": "bad\ntoken", "steamgriddb": "good"}),
            {"steamgriddb": "good"},
        )

    def test_settings_save_rejects_a_malformed_token(self):
        from handlers.settings import SettingsHandlers

        handler = object.__new__(SettingsHandlers)
        with self.assertRaises(ValueError):
            handler._save_settings_locked({"integration_tokens": {"igdb": "bad\ntoken"}})


class FlatpakProbeTests(unittest.TestCase):
    """PP-234: an uninstalled Flatpak is not an installed emulator."""

    def tearDown(self):
        defs.reset_flatpak_probe_cache()

    def test_flatpak_tool_without_the_app_is_not_a_prefix(self):
        defs.reset_flatpak_probe_cache()
        adapter = {"flatpak_app_id": "org.test.Missing", "native_exe": "", "executable_patterns": []}
        with mock.patch.object(defs, "IS_LINUX", True), mock.patch.object(
            defs, "flatpak_app_installed", return_value=False
        ):
            prefix = defs.detect_adapter_prefix(adapter, which=lambda name: "/usr/bin/" + name)
        self.assertEqual(prefix, [])

    def test_an_installed_app_still_yields_the_flatpak_prefix(self):
        defs.reset_flatpak_probe_cache()
        adapter = {"flatpak_app_id": "org.test.Present", "native_exe": "", "executable_patterns": []}
        with mock.patch.object(defs, "IS_LINUX", True), mock.patch.object(
            defs, "flatpak_app_installed", return_value=True
        ):
            prefix = defs.detect_adapter_prefix(adapter, which=lambda name: "/usr/bin/" + name)
        self.assertEqual(prefix, ["flatpak", "run", "org.test.Present"])

    def test_platform_selection_skips_an_uninstalled_flatpak(self):
        defs.reset_flatpak_probe_cache()
        missing = {
            "adapter_id": "a", "emulator_id": "a", "platform": "SNES",
            "flatpak_app_id": "org.test.Missing", "native_exe": "", "executable_patterns": [],
        }
        present = {
            "adapter_id": "b", "emulator_id": "b", "platform": "SNES",
            "flatpak_app_id": "", "native_exe": "snes9x", "executable_patterns": [],
        }
        def probe(app_id, **kwargs):
            return app_id == "org.test.Present"

        with mock.patch.object(defs, "IS_LINUX", True), mock.patch.object(
            defs, "flatpak_app_installed", side_effect=probe
        ), mock.patch.object(
            defs, "_registry", return_value={"by_platform": {"SNES": [missing, present]}}
        ), mock.patch.object(
            defs, "resolve_native_executable", side_effect=lambda name, which=None: f"/usr/bin/{name}"
        ):
            chosen = defs.detect_adapter_for_platform("SNES", which=lambda name: "/usr/bin/" + name)
        self.assertEqual(chosen["adapter_id"], "b")


class MergeProfilesCacheTests(unittest.TestCase):
    """PP-235: merging a caller's defs dir must not flush the shared registry."""

    def test_custom_defs_dir_does_not_reset_the_registry_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(defs, "_reset_registry_cache") as reset, mock.patch.object(
                defs, "load_adapters", return_value=[]
            ):
                self.assertEqual(defs.merge_profiles_from_definitions({}, defs_dir=directory), {})
        reset.assert_not_called()


class RepairApplyTests(unittest.TestCase):
    """PP-236: a cleared field is not overwritten and padding is repairable."""

    def _state(self, value):
        return {"games": [{"game_id": "g1", "name": "Game", "path": value}]}

    def test_padded_current_value_is_repaired(self):
        target = Path(tempfile.mkdtemp()) / "a.rom"
        target.write_bytes(b"x")
        state = self._state(f"  {target}.old  ")
        result = parity_repair.apply_repair(
            state,
            matches=[{"id": 0, "game_id": "g1", "field": "path", "from": f"{target}.old", "path": str(target)}],
            is_file=lambda path: Path(path) == target,
        )
        self.assertEqual(result["updated"], 1)
        self.assertEqual(state["games"][0]["path"], str(target))

    def test_cleared_current_value_is_not_overwritten(self):
        target = Path(tempfile.mkdtemp()) / "a.rom"
        target.write_bytes(b"x")
        state = self._state("")
        result = parity_repair.apply_repair(
            state,
            matches=[{"id": 0, "game_id": "g1", "field": "path", "from": "/old/a.rom", "path": str(target)}],
            is_file=lambda path: Path(path) == target,
        )
        self.assertEqual(result["updated"], 0)
        self.assertEqual(state["games"][0]["path"], "")
        self.assertEqual(result["skipped"][0]["reason"], "changed_since_preview")


class SaveVaultCopyTests(unittest.TestCase):
    """PP-237: the copy is bounded and reports the bytes it wrote."""

    def test_copy_reports_written_bytes_and_enforces_the_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "a.srm"
            source.write_bytes(b"0123456789")
            digest, written = vault._copy_with_sha256(source, Path(directory) / "copy.srm")
            self.assertEqual(written, 10)
            self.assertEqual(len(digest), 64)
            with self.assertRaises(vault.VaultLimitExceeded):
                vault._copy_with_sha256(source, Path(directory) / "big.srm", max_bytes=4)


def _journal_state():
    return {"games": [], "settings": {"library_journal_enabled": True}}


def _record(state, before, after, seconds):
    from pkg.parity.parity_library_sync import record_local_changes

    return record_local_changes(
        state, copy.deepcopy(before), copy.deepcopy(after),
        now=_ts(seconds),
    )


def _ts(seconds):
    from datetime import datetime, timedelta, timezone

    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _game(name, game_id, **extra):
    game = {"game_id": game_id, "name": name, "platform": "PC", "path": f"/games/{game_id}/run.sh"}
    game.update(extra)
    return game


class TimeMachineCausalityTests(unittest.TestCase):
    """PP-238: causal tips, tombstone ownership, and minimal-record reverts."""

    def test_a_skewed_child_beats_its_parent(self):
        from pkg.parity.parity_library_sync import bootstrap_local_catalog

        state = _journal_state()
        bootstrap_local_catalog(state, now=_ts(0))
        added = [_game("Quake", "g1")]
        _record(state, [], added, 10)
        state["games"] = added
        edited = [dict(added[0], name="Quake II")]
        # A peer clock that stepped backwards: the child predates its parent.
        _record(state, added, edited, 8)
        state["games"] = edited
        folded = tm.materialize_as_of(state, None, bypass_cache=True)
        self.assertEqual([row["name"] for row in folded["games"]], ["Quake II"])

    def test_a_tombstone_without_a_base_still_checks_game_ownership(self):
        from pkg.parity.parity_library_sync import make_event

        state = _journal_state()
        event = make_event(
            device_id="device", sequence=1, sync_key="game:g1", parents=(),
            tombstone=True, created_at=_ts(10),
        )
        state["library_sync"] = {"events": {event["event_id"]: event}}
        with self.assertRaises(tm.SyncValidationError):
            tm.plan_revert(state, event_id=event["event_id"], game_id="g-other")

    def test_reverting_a_minimal_record_is_not_a_noop(self):
        from pkg.parity.parity_library_sync import make_event

        state = _journal_state()
        event = make_event(
            device_id="device", sequence=1, sync_key="game:g1", parents=(),
            catalog={"game_id": "g1"}, created_at=_ts(10),
        )
        state["library_sync"] = {"events": {event["event_id"]: event}}
        plan = tm.plan_revert(state, event_id=event["event_id"])
        self.assertTrue(plan["record_change"])
        self.assertFalse(plan["noop"])
        applied = tm.apply_revert(state, plan)
        self.assertTrue(applied["changed"])
        self.assertEqual([game["game_id"] for game in state["games"]], ["g1"])


class SavesCacheTests(unittest.TestCase):
    """PP-239: the 2-second cache tracks every field the scan reads."""

    def test_a_steam_app_id_edit_invalidates_the_cache(self):
        games = [{"game_id": "g1", "name": "Game", "path": "/x", "steam_app_id": "10"}]
        calls = []

        def scan(rows, home=None, mutate=False):
            calls.append(len(rows))
            return {}

        with mock.patch.object(parity_saves, "scan_all_saves", side_effect=scan):
            parity_saves.games_with_saves(games)
            parity_saves.games_with_saves(games)
            games[0]["steam_app_id"] = "20"
            parity_saves.games_with_saves(games)
        self.assertEqual(len(calls), 2)

    def test_rescan_due_accepts_a_naive_now(self):
        from datetime import datetime

        settings = {"health_rescan": "daily", "last_health_rescan": "2020-01-01T00:00:00"}
        self.assertTrue(health.rescan_due(settings, now=datetime(2026, 1, 1, 0, 0, 0)))


class MultiDiscOrderTests(unittest.TestCase):
    """PP-240: `Disk 2` sorts before `Disk 10` in a generated playlist."""

    def test_ten_or_more_discs_keep_their_order(self):
        paths = [Path(f"/roms/Game (Disc {index}).cue") for index in (10, 2, 1)]
        groups = parity_import.group_multi_disc(paths)
        self.assertEqual([path.name for path in groups[0]], [
            "Game (Disc 1).cue", "Game (Disc 2).cue", "Game (Disc 10).cue",
        ])


class ImportPolicyTests(unittest.TestCase):
    """PP-241: `settings: null` no longer crashes, and `heroic_source` counts."""

    def test_settings_none_is_replaced_not_crashed(self):
        state = {"settings": None, "games": []}
        self.assertEqual(policy.list_exclusions(state), [])
        entry = policy.add_exclusion(state, "Steam", "42")
        self.assertEqual(entry["source"], "steam")
        self.assertEqual(policy.list_exclusions(state), [entry])
        self.assertEqual(policy.remove_exclusion(state, "Steam", "42"), 1)

    def test_heroic_source_is_used_for_a_merged_game(self):
        key = policy.exclusion_key({"heroic_app_id": "abc", "heroic_source": "Epic", "source": "Steam"})
        self.assertEqual(key, ("heroic", "Epic", "abc"))


class LegacyImportTests(unittest.TestCase):
    """PP-242: a nameless cart and an unresolvable path are reported, not raised."""

    def test_a_hidden_p8_file_is_skipped_with_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".p8").write_text("cart", encoding="utf-8")
            errors = []
            self.assertEqual(legacy.import_pico8(directory, errors=errors), [])
        self.assertTrue(any("no name" in error for error in errors))

    def test_a_realpath_failure_is_reported_instead_of_raised(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "game.p8").write_text("cart", encoding="utf-8")
            errors = []
            with mock.patch.object(legacy.os.path, "realpath", side_effect=OSError("boom")):
                games = legacy.import_pico8(directory, errors=errors)
        self.assertEqual(games, [])
        self.assertTrue(any("boom" in error for error in errors))


class WindowsStorefrontNameTests(unittest.TestCase):
    """PP-243: a drive-root install dir still names the game."""

    def test_ubisoft_falls_back_to_the_game_id(self):
        registry = {}
        for root, path in winstore.UBISOFT_REGISTRY:
            registry.setdefault(root, {})[path] = {
                "42": {"InstallDir": str(Path("/").resolve())},
            }
        games = winstore.import_ubisoft(
            registry=lambda root, path: registry.get(root, {}).get(path, {}),
            opener=lambda uri: True,
        )
        self.assertTrue(games)
        self.assertEqual(games[0]["name"], "Ubisoft 42")


class DiscoveryTests(unittest.TestCase):
    """PP-244: `"0"` playtime is not a short session; fields match case-insensitively."""

    def test_a_zero_playtime_string_is_not_a_short_session(self):
        games = [
            {"name": "Unplayed", "playtime_seconds": "0"},
            {"name": "Short", "playtime_seconds": 30},
        ]
        lists = parity_discovery.discovery_lists(games, limit=5)
        self.assertEqual(lists["short_sessions"], [1])

    def test_related_fields_ignore_case_and_padding(self):
        games = [
            {"name": "Base", "publisher": "SEGA"},
            {"name": "Other", "publisher": " sega "},
        ]
        related = parity_discovery.related_with_reasons(games, 0)
        self.assertEqual(related[0]["id"], 1)
        self.assertIn("same publisher", related[0]["reasons"])


class SetupPreviewFingerprintTests(unittest.TestCase):
    """PP-245: a ROM added in a subdirectory changes the folder fingerprint."""

    def test_a_nested_rom_changes_the_contents_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "roms" / "snes"
            nested.mkdir(parents=True)
            first = nested / "a.sfc"
            first.write_bytes(b"a")
            before = preview.folder_contents_fingerprint(root, [{"path": str(first)}])
            second = nested / "b.sfc"
            second.write_bytes(b"b")
            after = preview.folder_contents_fingerprint(
                root, [{"path": str(first)}, {"path": str(second)}]
            )
        self.assertNotEqual(before, after)


class ProviderPayloadTests(unittest.TestCase):
    """PP-246: non-object payloads, id validation, atomic cache, retry sleep."""

    def test_steamgriddb_tolerates_a_non_object_payload(self):
        with mock.patch.object(sgdb, "sgdb_request", return_value=[1, 2, 3]):
            self.assertEqual(sgdb.search_games("alpha"), [])
        with mock.patch.object(sgdb, "sgdb_request", return_value=None):
            with self.assertRaises(ValueError):
                sgdb.game_info(7)
        with mock.patch.object(sgdb, "sgdb_request", return_value={"data": None}):
            with self.assertRaises(ValueError):
                sgdb.game_info(7)
        with mock.patch.object(sgdb, "sgdb_request", return_value=[1]):
            self.assertEqual(sgdb.game_assets(7), [])

    def test_steamgriddb_rejects_boolean_and_non_positive_ids(self):
        for bad in (True, 0, -3, "x", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sgdb._game_id(bad)
        self.assertEqual(sgdb._game_id("42"), 42)

    def test_screenscraper_tolerates_a_non_object_payload(self):
        with mock.patch.object(ss, "ss_request", return_value=None):
            self.assertEqual(ss.search_games("alpha"), [])
        with mock.patch.object(ss, "ss_request", return_value=None):
            with self.assertRaises(ValueError):
                ss.game_info(7)

    def test_cache_put_is_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            sgdb.cache_put(directory, {"a": 1}, [{"id": 1}])
            ss.cache_put(directory, {"a": 1}, {"id": 1})
            for module in ("steamgrid", "screenscraper"):
                for path in (Path(directory) / module).iterdir():
                    if sys.platform != "win32":
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
                    json.loads(path.read_text(encoding="utf-8"))

    def test_no_trailing_sleep_after_the_last_failed_attempt(self):
        sleeps = []
        with mock.patch.object(ss, "credentials", return_value=("u", "p", "d", "dp")), mock.patch.object(
            ss, "_throttle", return_value=None
        ), mock.patch.object(ss, "urlopen", side_effect=OSError("network down")), mock.patch.object(
            ss.time, "sleep", side_effect=sleeps.append
        ):
            with self.assertRaises(ValueError):
                ss.ss_request("jeuInfos.php", {})
        # One backoff between attempts, none after the last failure.
        self.assertEqual(len(sleeps), ss._MAX_RETRIES - 1)


class SteamAchievementIdTests(unittest.TestCase):
    """PP-247: booleans, floats and non-ASCII digits are rejected."""

    def test_app_id_rejects_booleans_and_fraction_floats(self):
        for bad in (True, 440.9, "44a", -1, 0):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    achievements._app_id(bad)
        self.assertEqual(achievements._app_id(440.0), 440)
        self.assertEqual(achievements._app_id("440"), 440)

    def test_steam_id_rejects_unicode_digits(self):
        with self.assertRaises(ValueError):
            achievements._steam_id("١٢٣٤٥")
        self.assertEqual(achievements._steam_id("76561198000000000"), "76561198000000000")


class OBSBridgeHardeningTests(unittest.TestCase):
    """PP-248: blank record dir, repeated headers, oversized control frames."""

    def test_a_blank_record_directory_is_rejected(self):
        bridge = obs.OBSBridge(transport=mock.Mock())
        for blank in ("", "   ", None):
            with self.subTest(blank=blank):
                with self.assertRaises(ValueError):
                    bridge.set_record_directory(blank)

    def test_repeated_connection_headers_are_joined(self):
        transport = _handshake_transport(
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Connection: keep-alive\r\n"
            b"Connection: Upgrade\r\n"
            b"Upgrade: websocket\r\n"
            b"Sec-WebSocket-Accept: " + _accept() + b"\r\n\r\n"
        )
        bridge = obs.OBSBridge(transport=transport, key_factory=lambda: _KEY)
        bridge._handshake(bridge._deadline())

    def test_an_oversized_control_frame_is_rejected_before_the_payload(self):
        # Only the two header bytes are buffered: reading the payload first would
        # raise a timeout instead of the protocol error.
        transport = _RawTransport(bytes([0x89, 0x80 | 126]) + struct.pack("!H", 4096))
        bridge = obs.OBSBridge(transport=transport)
        with self.assertRaises(obs.OBSProtocolError):
            bridge._receive_frame(bridge._deadline())


_KEY = "dGhlIHNhbXBsZSBub25jZQ=="


def _accept():
    import base64
    import hashlib

    return base64.b64encode(
        hashlib.sha1((_KEY + obs._WEBSOCKET_GUID).encode("ascii")).digest()
    )


class _RawTransport:
    def __init__(self, payload):
        self._buffer = bytes(payload)

    def recv(self, size):
        chunk, self._buffer = self._buffer[:size], self._buffer[size:]
        if not chunk:
            raise TimeoutError("timed out")
        return chunk

    def sendall(self, data):
        return None

    def close(self):
        return None


def _handshake_transport(response):
    transport = _RawTransport(response)
    return transport


class FindLatestRecordingTests(unittest.TestCase):
    """PP-249: an unstattable entry does not turn the probe into a 500."""

    def test_is_file_oserror_does_not_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "clip.mp4").write_bytes(b"x")
            with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
                self.assertIsNone(parity_integrations.find_latest_recording(directory))


class StorefrontPaginationTests(unittest.TestCase):
    """PP-252: echoing the caller's cursor is a cycle, not a second fetch."""

    def test_an_echoed_initial_cursor_is_detected_after_one_page(self):
        calls = []

        def hook(root, plugin_id, action, payload, timeout=None, **kwargs):
            calls.append(payload["cursor"])
            return {"entries": [{"id": "1", "name": "One"}], "next_cursor": payload["cursor"]}, ""

        with mock.patch.object(storefront, "plugin_manifest", return_value={"id": "vendor.store"}), mock.patch.object(
            storefront, "require_plugin_capability", return_value={}
        ), mock.patch.object(storefront, "require_network_grant", return_value=None), mock.patch.object(
            storefront, "run_plugin_hook", side_effect=hook
        ), mock.patch.object(storefront, "plugin_settings_values", return_value={}):
            with self.assertRaises(ValueError):
                storefront._storefront_rows(
                    "vendor.store", {}, action="catalog", collection="entries", cursor="page-2",
                )
        self.assertEqual(calls, ["page-2"])


if __name__ == "__main__":
    unittest.main()
