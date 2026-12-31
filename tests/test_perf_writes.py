import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
import sys
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


from state_store import (
    STATE_SCHEMA_VERSION,
    JsonStateStore,
    StateCorruptError,
    StateSchemaTooOldError,
    normalize_state,
)


class PerfWriteTests(unittest.TestCase):
    def make_store(self, directory, snapshot_limit=5, snapshot_debounce=0.0):
        return JsonStateStore(
            Path(directory) / "library.json",
            snapshot_limit=snapshot_limit,
            snapshot_debounce=snapshot_debounce,
        )

    def test_single_backup_copy_per_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            store.save({"games": [{"game_id": "g1", "name": "One"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            self.assertTrue(store.backup_path.is_file())
            primary = json.loads(store.path.read_text(encoding="utf-8"))
            backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
            self.assertEqual(primary["games"][0]["name"], "One")
            self.assertEqual(backup["games"][0]["name"], "One")

    def test_backup_matches_primary_after_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "First"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            store.save({"games": [{"game_id": "g1", "name": "Second"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            primary = json.loads(store.path.read_text(encoding="utf-8"))
            backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
            self.assertEqual(primary["games"][0]["name"], "Second")
            self.assertEqual(backup["games"][0]["name"], "Second")

    def test_backup_never_contains_uncommitted_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "Before"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            with mock.patch("os.replace", side_effect=OSError("simulated failure")):
                with self.assertRaises(OSError):
                    store.save({"games": [{"game_id": "g1", "name": "After"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            primary = json.loads(store.path.read_text(encoding="utf-8"))
            backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
            self.assertEqual(primary["games"][0]["name"], "Before")
            self.assertEqual(backup["games"][0]["name"], "Before", "backup must hold the previous good state")

    def test_large_library_writes_compact_json(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            games = [{"game_id": f"g{i}", "name": f"Game {i}", "description": "x" * 200} for i in range(20000)]
            state = {"games": games, "profiles": {}, "history": [], "settings": {}, "playlists": []}
            store.save(state)
            raw = store.path.read_text(encoding="utf-8")
            self.assertNotIn("\n  \"game_id\"", raw, "large libraries must be serialized compactly")
            self.assertGreater(store.path.stat().st_size, 1024 * 1024)
            loaded = json.loads(raw)
            self.assertEqual(len(loaded["games"]), 20000)

    def test_small_library_stays_readable_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            state = {"games": [{"game_id": "g1", "name": "One"}], "profiles": {}, "history": [], "settings": {}, "playlists": []}
            store.save(state)
            raw = store.path.read_text(encoding="utf-8")
            self.assertGreater(raw.count("\n"), 1, "small library files should remain human-readable")
            self.assertEqual(json.loads(raw)["games"][0]["name"], "One")

    def test_update_returns_committed_state_by_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            state, result = store.update_with_result(
                lambda current: current["games"].append({"game_id": "g1", "name": "One"})
            )
            self.assertEqual(result, None)
            self.assertEqual([game["name"] for game in state["games"]], ["One"])
            reloaded = store.load()
            self.assertEqual(reloaded["games"][0]["name"], "One", "committed state must be persisted")

    def test_update_returns_detached_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            state = store.update(
                lambda current: current["games"].append({"game_id": "g1", "name": "One"})
            )
            self.assertEqual([game["name"] for game in state["games"]], ["One"])
            state["games"][0]["name"] = "Mutated"
            reloaded = store.load()
            self.assertEqual(reloaded["games"][0]["name"], "One", "returned state must not alias stored state")

    def test_warm_commit_detaches_mutator_owned_records(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_limit=0)
            record = {"game_id": "g1", "name": "One", "tags": ["a"]}
            store.update(lambda current: current["games"].append(record))
            record["name"] = "Changed outside transaction"
            record["tags"].append("outside")
            reloaded = store.load()
            self.assertEqual(reloaded["games"][0]["name"], "One")
            self.assertEqual(reloaded["games"][0]["tags"], ["a"])
            # A later warm write must not persist the detached external edit.
            store.update(lambda current: current["settings"].update({"warm": True}))
            reloaded = store.load()
            self.assertEqual(reloaded["games"][0]["name"], "One")
            self.assertEqual(reloaded["games"][0]["tags"], ["a"])

    def test_warm_commit_detaches_nested_records_and_results(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_limit=0)
            store.save({"games": [{"game_id": "g1", "name": "One", "launchers": []}]})
            launcher = {"path": "committed"}
            state, result = store.update_with_result(
                lambda current: (current["games"][0]["launchers"].append(launcher) or current["games"][0])
            )
            launcher["path"] = "outside transaction"
            result["name"] = "outside result"
            self.assertEqual(store.load()["games"][0]["launchers"][0]["path"], "committed")
            self.assertEqual(store.load()["games"][0]["name"], "One")
            self.assertEqual(state["games"][0]["name"], "One")

    def test_warm_commit_detaches_deep_nested_assignment(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_limit=0)
            store.save({
                "games": [{"game_id": "g1", "name": "One", "launchers": [{"path": "p"}]}],
            })
            args = ["committed"]
            store.update_with_result(
                lambda current: current["games"][0]["launchers"][0].__setitem__("args", args)
            )
            args.append("outside transaction")
            self.assertEqual(store.load()["games"][0]["launchers"][0]["args"], ["committed"])

    def test_current_schema_update_uses_in_place_validation(self):
        """Single-field writes must not deep-copy the complete game catalog."""
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_limit=0)
            store.save({"games": [{"game_id": "g1", "name": "One"}]})
            with mock.patch("state_store.normalize_state", side_effect=AssertionError("slow normalizer called")):
                state, _ = store.update_with_result(
                    lambda current: current["games"][0].__setitem__("favorite", True)
                )
            self.assertTrue(state["games"][0]["favorite"])

    def test_write_failure_keeps_primary_and_backup_consistent(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "Before"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            with mock.patch("os.replace", side_effect=OSError("simulated failure")):
                with self.assertRaises(OSError):
                    store.save({"games": [{"game_id": "g1", "name": "After"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            primary = json.loads(store.path.read_text(encoding="utf-8"))
            backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
            self.assertEqual(primary["games"][0]["name"], "Before")
            self.assertEqual(backup["games"][0]["name"], "Before")

    def test_recover_still_restores_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "Good"}], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            store.path.write_text("{corrupt", encoding="utf-8")
            recovered = store.recover()
            self.assertEqual(recovered["games"][0]["name"], "Good")
            self.assertEqual(json.loads(store.path.read_text(encoding="utf-8"))["games"][0]["name"], "Good")

    def test_mutation_latency_under_load(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_debounce=30.0)
            games = [{"game_id": f"game-{i:06d}", "name": f"Title {i}", "platform": "PC", "favorite": False} for i in range(10000)]
            store.save({"games": games, "profiles": {}, "history": [], "settings": {}, "playlists": []})

            # Warm in-memory cache
            store.load_readonly()

            with mock.patch.object(store, "_load_unlocked", wraps=store._load_unlocked) as load_spy:
                start = time.perf_counter()
                for i in range(5):
                    store.update_with_result(
                        lambda s, val=bool(i % 2): s["games"][0].__setitem__("favorite", val),
                        isolate=False,
                    )
                elapsed_total = time.perf_counter() - start
                load_spy.assert_not_called()
                avg_ms = (elapsed_total / 5.0) * 1000.0
                # Coverage and shared CI runners add overhead; keep the check about avoiding reloads.
                # `make check` always runs tests under coverage (COVERAGE_RUN=1, set by
                # scripts/check_tests.py), so give local-coverage runs the same headroom as CI.
                under_overhead = os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("COVERAGE_RUN") == "1"
                limit_ms = 200.0 if under_overhead else 80.0
                self.assertLess(avg_ms, limit_ms, f"Average mutation latency {avg_ms:.2f}ms should be < {limit_ms:.0f}ms")
    def test_snapshot_rotation_debounce(self):
        with tempfile.TemporaryDirectory() as directory:
            # Debounce snapshots to at most 1 per 30 seconds
            store = self.make_store(directory, snapshot_limit=5, snapshot_debounce=30.0)
            store.save({"games": [{"game_id": "g1", "name": "Burst 1"}]})
            for i in range(2, 10):
                gid = f"g{i}"
                gname = f"Burst {i}"
                store.update(lambda s, gid=gid, gname=gname: s["games"].append({"game_id": gid, "name": gname}))
            # Burst within 30s should create exactly 1 snapshot
            self.assertEqual(len(store.snapshots()), 1)

            # Force snapshot rotation or manual expiry
            store._rotate_snapshots(force=True)
            self.assertEqual(len(store.snapshots()), 2)

    def test_atomic_recovery_on_write_interruption(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "Committed"}]})

            # Simulate an exception during write (e.g. disk write failure)
            with mock.patch("os.fsync", side_effect=OSError("Disk write failed")):
                with self.assertRaises(OSError):
                    store.update(lambda s: s["games"].append({"game_id": "g2", "name": "Corrupt"}))

            # The cache was cleared and reloading gives the committed state
            reloaded = store.load()
            self.assertEqual(len(reloaded["games"]), 1)
            self.assertEqual(reloaded["games"][0]["name"], "Committed")

    def test_internal_primary_indexes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({
                "schema_version": 6,
                "games": [
                    {"game_id": "game-doom", "name": "Doom", "platform": "PC"},
                    {"game_id": "game-quake", "name": "Quake", "platform": "PC"},
                    {"game_id": "game-mario", "name": "Super Mario", "platform": "SNES"},
                ],
                "profiles": {}, "history": [], "settings": {}, "playlists": [],
                "queue": [], "notifications": [], "ui_state": {}, "active_sessions": [],
            })

            # Check direct lookup by ID
            g1 = store.get_game_by_id("game-doom")
            self.assertIsNotNone(g1)
            self.assertEqual(g1["name"], "Doom")
            self.assertIsNone(store.get_game_by_id("nonexistent"))

            # Check direct lookup by Platform
            pc_games = store.get_games_by_platform("PC")
            self.assertEqual(len(pc_games), 2)
            self.assertEqual([g["name"] for g in pc_games], ["Doom", "Quake"])
            snes_games = store.get_games_by_platform("SNES")
            self.assertEqual(len(snes_games), 1)
            self.assertEqual(snes_games[0]["name"], "Super Mario")
            self.assertEqual(store.get_games_by_platform("NES"), [])

            # Check index properties
            self.assertEqual(set(store.games_by_id.keys()), {"game-doom", "game-quake", "game-mario"})
            self.assertEqual(set(store.games_by_platform.keys()), {"PC", "SNES"})

    def test_cache_invalidation_on_external_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({
                "schema_version": 6,
                "games": [{"game_id": "game-initial", "name": "Initial"}],
                "profiles": {}, "history": [], "settings": {}, "playlists": [],
                "queue": [], "notifications": [], "ui_state": {}, "active_sessions": [],
            })

            # Cache is warmed
            self.assertEqual(store.load_readonly()["games"][0]["name"], "Initial")

            # External process writes to the state file
            raw = json.loads(store.path.read_text(encoding="utf-8"))
            raw["games"][0]["name"] = "Externally Modified"
            time.sleep(0.01)  # Ensure mtime advance
            store.path.write_text(json.dumps(raw), encoding="utf-8")

            # store detects signature mismatch and reloads
            reloaded = store.load_readonly()
            self.assertEqual(reloaded["games"][0]["name"], "Externally Modified")
            self.assertEqual(store.get_game_by_id("game-initial")["name"], "Externally Modified")

    def test_backup_fallback_when_link_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            with mock.patch("os.link", side_effect=OSError("Cross-device link")):
                store.save({"games": [{"game_id": "g1", "name": "Fallback"}]})
            self.assertTrue(store.backup_path.is_file())
            backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
            self.assertEqual(backup["games"][0]["name"], "Fallback")

    def test_schema_migrations_v1_through_v6(self):
        v1_list = [{"name": "Legacy 1", "path": "/roms/1.nes", "platform": "NES"}]
        state, changed = normalize_state(v1_list)
        self.assertTrue(changed)
        self.assertEqual(state["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(len(state["games"]), 1)
        self.assertTrue(state["games"][0]["game_id"].startswith("game-"))
        self.assertIn("ui_state", state)
        self.assertIn("active_sessions", state)
        self.assertIn("queue", state)
        self.assertIn("notifications", state)

    def test_secure_text_write(self):
        from state_store import secure_text_write
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "secret.token"
            secure_text_write(target, "super-secret-token")
            self.assertEqual(target.read_text(encoding="utf-8"), "super-secret-token")
            # Verify owner-only permissions (0o600) where POSIX modes exist.
            if os.name != "nt":
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_backend_io_helpers(self):
        from backend_io import (
            atomic_write_bytes, atomic_write_text, atomic_copy_stream,
            contained_path, fsync_directory
        )
        import io

        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "test.bin"
            atomic_write_bytes(p, b"bytes-data")
            self.assertEqual(p.read_bytes(), b"bytes-data")

            p_txt = Path(directory) / "test.txt"
            atomic_write_text(p_txt, "text-data")
            self.assertEqual(p_txt.read_text(encoding="utf-8"), "text-data")

            p_stream = Path(directory) / "stream.bin"
            stream = io.BytesIO(b"stream-data")
            atomic_copy_stream(stream, p_stream)
            self.assertEqual(p_stream.read_bytes(), b"stream-data")

            fsync_directory(Path(directory))
            resolved = contained_path(p_txt, [directory], must_exist=True)
            self.assertEqual(resolved, p_txt.resolve())

            with self.assertRaises(ValueError):
                contained_path(Path("/etc/shadow"), [directory])
            with self.assertRaises(FileNotFoundError):
                contained_path(Path(directory) / "nonexistent", [directory], must_exist=True)

    def test_corrupt_state_handling(self):
        from state_store import normalize_state
        with self.assertRaises(StateCorruptError):
            normalize_state("not a dict or list")

        with self.assertRaises(StateCorruptError):
            normalize_state({"schema_version": 999})

        with self.assertRaises(StateCorruptError):
            normalize_state({"schema_version": 1, "games": "invalid"})

        with self.assertRaises(StateCorruptError):
            normalize_state({"schema_version": 6, "games": ["not-a-dict"]})

    def test_restore_snapshot_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory, snapshot_limit=3)
            store.save({"games": [{"game_id": "g1", "name": "One"}]})
            snapshots = store.snapshots()
            self.assertEqual(len(snapshots), 1)

            # Restoring valid snapshot
            state = store.restore_snapshot(snapshots[0]["name"])
            self.assertEqual(state["games"][0]["name"], "One")

            # Restoring unknown snapshot raises StateCorruptError
            with self.assertRaises(StateCorruptError):
                store.restore_snapshot("nonexistent_snapshot.json")

    def test_json_dumps_and_loads(self):
        from state_store import _json_dumps, _json_dump_file, _json_load, _json_dumps_bytes
        import io

        data = {"hello": "world", "num": 123}
        serialized = _json_dumps(data, indent=2)
        self.assertIn("hello", serialized)

        b = _json_dumps_bytes(data)
        self.assertIsInstance(b, bytes)

        buf = io.StringIO()
        _json_dump_file(data, buf)
        buf.seek(0)
        loaded = _json_load(buf)
        self.assertEqual(loaded, data)

    def test_identity_and_game_id_normalization_edge_cases(self):
        from state_store import _identity_payload, _stable_game_id, _normalize_game_ids, _normalize_feature_fields

        # Game with only name and no path or external IDs
        payload = _identity_payload({"name": "Standalone Game"})
        self.assertEqual(payload.get("name"), "Standalone Game")

        # Stable ID generation
        gid = _stable_game_id({"name": "Standalone Game"})
        self.assertTrue(gid.startswith("game-"))

        # Collision suffix handling
        games = [
            {"game_id": "game-dup", "name": "Game A"},
            {"game_id": "game-dup", "name": "Game B"},
            {"game_id": "game-dup", "name": "Game C"},
            {"game_id": "game-0123456789abcdef01234567-1", "name": "Legacy Indexed"},
        ]
        changed = _normalize_game_ids(games)
        self.assertTrue(changed)
        ids = [g["game_id"] for g in games]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(ids[0], "game-dup")
        self.assertEqual(ids[1], "game-dup-2")
        self.assertEqual(ids[2], "game-dup-3")

        # Normalize feature fields capping and cleaning
        state = {
            "queue": list(range(600)),
            "notifications": list(range(300)),
            "active_sessions": [{"id": 1}, "not-a-dict"],
            "games": [{"game_id": "g1", "tags": "not-a-list"}],
        }
        changed = _normalize_feature_fields(state)
        self.assertTrue(changed)
        self.assertEqual(len(state["queue"]), 500)
        self.assertEqual(len(state["notifications"]), 200)
        self.assertEqual(state["active_sessions"], [{"id": 1}])
        self.assertEqual(state["games"][0]["tags"], [])

    def test_snapshot_limit_zero_and_clean_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            # Snapshot limit 0 disables rotation
            store = self.make_store(directory, snapshot_limit=0)
            store.save({"games": [{"game_id": "g1", "name": "NoSnap"}]})
            self.assertEqual(len(store.snapshots()), 0)

    def test_recover_when_backup_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            with self.assertRaises(StateCorruptError):
                store.recover()

    def test_migration_pipeline_v1_to_v6_explicit(self):
        # Test v1 migration with non-list legacy aliases and non-list tags
        v1_state = {
            "schema_version": 1,
            "games": [
                {
                    "game_id": "game-0123456789abcdef01234567-1",
                    "name": "Game 1",
                    "path": "/games/g1.rom",
                    "platform": "NES",
                    "steam_app_id": "100",
                    "legacy_game_ids": "not-a-list",
                    "tags": "not-a-list",
                },
                {"name": "Game 2", "heroic_app_id": "200"},
                {"name": "Game 3", "lutris_id": "300"},
                {"name": "Game 4", "gameyfin_id": "400"},
                {"name": "Game 5", "launchbox_db_id": "500"},
            ],
            "queue": "not-a-list",
            "notifications": "not-a-list",
            "ui_state": "not-a-dict",
            "active_sessions": "not-a-list",
        }
        normalized, changed = normalize_state(v1_state)
        self.assertTrue(changed)
        self.assertEqual(normalized["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(len(normalized["games"]), 5)
        self.assertEqual(normalized["queue"], [])
        self.assertEqual(normalized["notifications"], [])
        self.assertEqual(normalized["ui_state"], {})
        self.assertEqual(normalized["active_sessions"], [])

    def test_load_and_load_readonly_refuse_schema_older_than_7(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            legacy = {"schema_version": 1, "games": [{"name": "Legacy", "path": "/bin/true"}]}
            raw = json.dumps(legacy)
            store.path.write_text(raw, encoding="utf-8")

            with self.assertRaises(StateSchemaTooOldError):
                store.load()
            self.assertEqual(store.path.read_text(encoding="utf-8"), raw)

            store._clear_cache()
            with self.assertRaises(StateSchemaTooOldError):
                store.load_readonly()
            self.assertEqual(store.path.read_text(encoding="utf-8"), raw)

    def test_recover_when_backup_corrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.backup_path.write_text("invalid json", encoding="utf-8")
            with self.assertRaises(StateCorruptError):
                store.recover()

    def test_remember_non_list_games(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store._remember({"games": "not-a-list"}, adopt=True)
            self.assertEqual(store.games_by_id, {})
            self.assertEqual(store.games_by_platform, {})

    def test_ensure_loaded_refuses_schema_older_than_7(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            legacy = {"schema_version": 1, "games": [{"name": "Legacy", "path": "/bin/true"}]}
            raw = json.dumps(legacy)
            store.path.write_text(raw, encoding="utf-8")
            with self.assertRaises(StateSchemaTooOldError):
                store.get_game_by_id("legacy")
            self.assertEqual(store.path.read_text(encoding="utf-8"), raw)

    def test_medium_library_above_compact_threshold_compacts(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            # 100 games (<500) but large description (>1MB total)
            games = [{"game_id": f"g{i}", "name": f"G{i}", "desc": "y" * 15000} for i in range(100)]
            store.save({"games": games})
            self.assertGreater(store.path.stat().st_size, 1024 * 1024)

    def test_save_load_round_trips_are_host_independent(self):
        """A save/load round trip must not depend on what is installed.

        This replaced a test that installed a fake ``orjson`` and skipped itself
        whenever the real one was absent -- which, in CI, was always. The write
        path used to be able to swap serializers based on the host; now there is
        exactly one, and this asserts the round trip holds for both the compact
        (large library) and pretty (small library) shapes unconditionally.
        """
        with tempfile.TemporaryDirectory() as directory:
            store = self.make_store(directory)
            store.save({"games": [{"game_id": "g1", "name": "RoundTrip"}]})
            self.assertEqual(store.load()["games"][0]["name"], "RoundTrip")

            games = [{"game_id": f"g{i}", "name": f"G{i}"} for i in range(600)]
            store.save({"games": games})
            self.assertEqual(len(store.load()["games"]), 600)

    def test_state_store_imports_no_third_party_json_library(self):
        import ast

        import state_store

        source = Path(state_store.__file__).read_text(encoding="utf-8")
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported.add(node.module.split(".", 1)[0])
        for module in ("orjson", "ujson", "simplejson", "rapidjson"):
            self.assertNotIn(
                module,
                imported,
                f"persistence must not import {module}; scripts/check_dependencies.py enforces this",
            )

class WriteCoalesceTests(unittest.TestCase):
    """F1: 50ms micro-batch coalesce, single fsync per batch."""

    def test_coalesce_window_is_50ms(self):
        from state_store import WRITE_COALESCE_WINDOW, WRITE_COALESCE_MS
        self.assertEqual(WRITE_COALESCE_MS, 50)
        self.assertAlmostEqual(WRITE_COALESCE_WINDOW, 0.05)

    def test_coalesce_single_fsync_when_window_not_exceeded(self):
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save({"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            with mock.patch("state_store.os.fsync") as m_fsync, mock.patch("state_store.fsync_directory") as m_fdir:
                store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
                store.coalesced_update(lambda s: s["games"].append({"game_id": "g2", "name": "B"}))
                time.sleep(0.07)
                store.flush_coalesced()
                # One committed write flushes the primary temp file and the
                # backup copy it is about to publish (the backup used to be
                # renamed without an fsync, which could leave it truncated).
                # Two separately-flushed batches would double this.
                self.assertEqual(m_fsync.call_count, 2, "two rapid coalesced writes should result in single commit (primary + backup fsync)")
                self.assertEqual(m_fdir.call_count, 1)
                # data should be persisted
                reloaded = store.load()
                self.assertEqual(len(reloaded["games"]), 2)

    def test_coalesce_two_fsyncs_when_window_exceeded(self):
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save({"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            with mock.patch("state_store.os.fsync") as m_fsync, mock.patch("state_store.fsync_directory") as m_fdir:
                store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
                time.sleep(0.07)
                store.flush_coalesced()
                # first batch flushed: primary + backup fsync
                self.assertEqual(m_fsync.call_count, 2)
                m_fsync.reset_mock()
                m_fdir.reset_mock()
                store.coalesced_update(lambda s: s["games"].append({"game_id": "g2", "name": "B"}))
                time.sleep(0.07)
                store.flush_coalesced()
                self.assertEqual(m_fsync.call_count, 2, "second batch after window should be a separate commit")
                reloaded = store.load()
                self.assertEqual(len(reloaded["games"]), 2)

    def test_coalesced_update_with_result_returns_state(self):
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save({"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            state, result = store.coalesced_update_with_result(lambda s: s["games"].append({"game_id": "g1", "name": "A"}) or "ok")
            self.assertEqual(result, "ok")
            self.assertEqual(len(state["games"]), 1)
            # in-memory should already reflect
            self.assertEqual(len(store._cached_state["games"]), 1)
            store.flush_coalesced()
            self.assertEqual(len(store.load()["games"]), 1)

    def test_coalesce_preserves_read_your_writes(self):
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save({"games": [{"game_id": "g0", "name": "Zero"}]})
            store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "One"}))
            # without flush, in-memory should already have both
            self.assertEqual(len(store._cached_state["games"]), 2)
            store.flush_coalesced()
            self.assertEqual(len(store.load()["games"]), 2)


class CoalesceCommitOrderingTests(unittest.TestCase):
    """The sweep's ordering rules between coalesced snapshots and full commits.

    The coalesce timer is set far beyond the test so the background flush
    cannot race the assertions: every flush in these tests is explicit.
    """

    BASE = {"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []}

    def _store(self, directory):
        from state_store import JsonStateStore
        store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
        store.save(json.loads(json.dumps(self.BASE)))
        store._coalesce_window = 60.0
        return store

    def test_full_commit_discards_an_older_coalesced_snapshot(self):
        # A coalesced snapshot taken before a full commit is older than the
        # file. Flushing it later rolled the committed game back.
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            store.update(lambda s: s["games"].append({"game_id": "g2", "name": "B"}))
            store.flush_coalesced()
            ids = [game["game_id"] for game in store.load()["games"]]
            self.assertEqual(ids, ["g1", "g2"], "flushing a stale coalesced snapshot must not drop g2")

    def test_pending_coalesced_state_is_cleared_by_a_full_write(self):
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)
            store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            store.update(lambda s: s["games"].append({"game_id": "g2", "name": "B"}))
            self.assertIsNone(store._coalesce_pending_state)

    def test_a_raising_coalesced_mutator_leaves_no_half_applied_cache(self):
        # The mutator writes to the cache before it raises. The cache must be
        # discarded, or the half-applied game is visible until the next reload.
        with tempfile.TemporaryDirectory() as directory:
            store = self._store(directory)

            def half_then_fail(state):
                state["games"].append({"game_id": "ghost", "name": "Ghost"})
                raise ValueError("boom")

            with self.assertRaises(ValueError):
                store.coalesced_update(half_then_fail)
            self.assertEqual(store.load()["games"], [], "a failed coalesced mutation must not persist in memory")
            store.flush_coalesced()
            self.assertEqual(store.load()["games"], [])

    def test_unchanged_digest_still_writes_after_another_process_changed_the_file(self):
        # store commits {g1}; another writer empties the file; store then
        # produces {g1} again. The digest of its own last commit matches, but the
        # file is no longer its commit, so the write must still happen.
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.json"
            store = JsonStateStore(path, snapshot_debounce=0)
            store.save(json.loads(json.dumps(self.BASE)))
            store.update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            other = JsonStateStore(path, snapshot_debounce=0)
            other.update(lambda s: s["games"].clear())
            store.update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            fresh = JsonStateStore(path, snapshot_debounce=0)
            self.assertEqual([g["game_id"] for g in fresh.load()["games"]], ["g1"],
                             "a mutation equal to our last commit must not be skipped when the file changed")


class SnapshotRotationTieTests(unittest.TestCase):
    def test_rotation_keeps_the_newest_snapshot_even_with_the_oldest_mtime(self):
        # Snapshots are hard links that can share an mtime. The newest one is
        # given the oldest mtime here, so an mtime-ordered prune deletes it.
        from state_store import JsonStateStore
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_limit=2, snapshot_debounce=0)
            store.save({"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []})
            # save() rotates too; clear that snapshot so only the names below exist.
            for stale in store.snapshots_dir.glob("*.json"):
                stale.unlink()
            store.snapshots_dir.mkdir(parents=True, exist_ok=True)
            older = [
                "20240101T000000000000Z-00000001-aaaaaaaa.json",
                "20250102T000000000000Z-00000002-bbbbbbbb.json",
            ]
            # Dated before today, so the snapshot this rotation takes sorts newest.
            newest = "20260103T000000000000Z-00000003-cccccccc.json"
            for name in older:
                (store.snapshots_dir / name).write_text("{}", encoding="utf-8")
                os.utime(store.snapshots_dir / name, (2_000_000, 2_000_000))
            (store.snapshots_dir / newest).write_text("{}", encoding="utf-8")
            os.utime(store.snapshots_dir / newest, (1_000_000, 1_000_000))
            store._rotate_snapshots(force=True)
            kept = {path.name for path in store.snapshots_dir.glob("*.json")}
            self.assertEqual(len(kept), 2)
            self.assertIn(newest, kept, "the newest snapshot by name must survive rotation")
            fresh = (kept - {newest}).pop()
            self.assertGreater(fresh, newest, "the snapshot taken by this rotation is the newest and must be kept")
            self.assertEqual(store.snapshots()[0]["name"], fresh, "snapshots() lists the newest kept snapshot first")


class CoalesceDurabilityTests(unittest.TestCase):
    """PC-53/PC-54: the backup is flushed, and a coalesced batch is not lost."""

    BASE = {"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []}

    def test_backup_copy_is_fsynced_before_it_replaces_the_backup(self):
        import state_store
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save(json.loads(json.dumps(self.BASE)))
            flushed = []
            real = state_store._fsync_file

            def recording(path):
                flushed.append((Path(path).name, Path(path).read_bytes()))
                return real(path)

            with mock.patch.object(state_store, "_fsync_file", side_effect=recording):
                store.update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            self.assertEqual(len(flushed), 1, "the backup copy must be flushed exactly once per commit")
            name, payload = flushed[0]
            self.assertTrue(name.startswith(".library.json.bak."), name)
            self.assertTrue(name.endswith(".tmp"), name)
            self.assertEqual(json.loads(payload)["games"][0]["name"], "A")
            self.assertEqual(
                json.loads(store.backup_path.read_text(encoding="utf-8"))["games"][0]["name"], "A"
            )

    def test_a_coalesced_batch_survives_an_immediate_process_exit(self):
        # The coalesce timer is a daemon thread, so before this the batch the
        # caller was told succeeded vanished when the process exited inside the
        # window. The window is widened so the timer cannot cover for it.
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.json"
            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(root)!r})\n"
                f"sys.path.insert(0, {str(root / 'app')!r})\n"
                "from pathlib import Path\n"
                "from state_store import JsonStateStore\n"
                f"store = JsonStateStore(Path({str(path)!r}), snapshot_debounce=0)\n"
                "store.save({'games': []})\n"
                "store._coalesce_window = 60.0\n"
                "store.coalesced_update(lambda s: s['games'].append({'game_id': 'g1', 'name': 'A'}))\n"
                "print('committed')\n"
            )
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("committed", completed.stdout)
            fresh = JsonStateStore(path, snapshot_debounce=0)
            self.assertEqual([game["game_id"] for game in fresh.load()["games"]], ["g1"])

    def test_a_coalesced_snapshot_does_not_overwrite_another_writers_commit(self):
        # The batch is built from one file state; when another process commits
        # before the flush, writing the snapshot would roll that commit back.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.json"
            store = JsonStateStore(path, snapshot_debounce=0)
            store.save(json.loads(json.dumps(self.BASE)))
            store._coalesce_window = 60.0
            store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            other = JsonStateStore(path, snapshot_debounce=0)
            other.update(lambda s: s["games"].append({"game_id": "g2", "name": "B"}))
            store.flush_coalesced()
            fresh = JsonStateStore(path, snapshot_debounce=0)
            self.assertEqual(
                [game["game_id"] for game in fresh.load()["games"]],
                ["g2"],
                "a stale coalesced snapshot must be dropped, not written over a newer commit",
            )

    def test_coalesced_mutation_is_locked_against_other_processes(self):
        # The mutation, not just the flush, has to run under the file lock: a
        # base read outside it let another writer's commit be overwritten.
        with tempfile.TemporaryDirectory() as directory:
            store = JsonStateStore(Path(directory) / "library.json", snapshot_debounce=0)
            store.save(json.loads(json.dumps(self.BASE)))
            store._coalesce_window = 60.0
            held = []
            real = store._file_lock

            def recording(exclusive):
                held.append(exclusive)
                return real(exclusive)

            with mock.patch.object(store, "_file_lock", recording):
                store.coalesced_update(lambda s: s["games"].append({"game_id": "g1", "name": "A"}))
            self.assertEqual(held, [True], "the coalesced mutation must hold the exclusive file lock")


if __name__ == "__main__":
    unittest.main()
