"""Unit tests for performance benchmark harness."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import scripts.perf_bench as pb  # noqa: E402


class FakeProcess:
    def terminate(self):
        pass

    def wait(self, timeout=None):
        pass

    def kill(self):
        pass


class PerfBenchTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            "GITHUB_ACTIONS": os.environ.pop("GITHUB_ACTIONS", None),
            "OPENBOX_PERF_STRICT": os.environ.pop("OPENBOX_PERF_STRICT", None),
            "OPENBOX_PERF_CI_MULT": os.environ.pop("OPENBOX_PERF_CI_MULT", None),
            "OPENBOX_PERF_CI_WRITE_MULT": os.environ.pop("OPENBOX_PERF_CI_WRITE_MULT", None),
        }

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_benchmark_routes_and_structure(self):
        requested_paths = []

        def fake_request(origin, token, path, method="GET", body=None, timeout=120, gzip=False):
            requested_paths.append((method, path))
            return 0.005, b'{"games":[],"facets":[],"ok":true,"updated":1,"added":0,"found":0}'

        fake_server = (FakeProcess(), "http://127.0.0.1:9999", "test-token")
        with mock.patch.object(pb, "_start_server", return_value=fake_server), \
             mock.patch.object(pb, "_request", side_effect=fake_request):
            results = pb.benchmark("/tmp/fake-data-dir", runs=1)

        self.assertIn("library", results)
        self.assertIn("library_gzip", results)
        self.assertIn("filtered_query", results)
        self.assertIn("facet", results)
        self.assertIn("single_mutation", results)
        self.assertIn("bulk_mutation", results)
        self.assertIn("import_empty_folder", results)
        self.assertIn("media_index", results)
        self.assertIn("title_indexed_search", results)
        self.assertIn("bigbox_coverflow", results)
        self.assertIn("archive_inspection", results)
        self.assertIn("throughput", results)
        paths = [p for _, p in requested_paths]
        self.assertIn("/api/v2/library", paths)
        self.assertIn("/api/v2/library?offset=0&limit=500", paths)
        self.assertIn("/api/v2/explorer/facets?field=genre", paths)
        self.assertIn("/api/v2/games/bulk", paths)
        self.assertIn("/api/v2/import", paths)
        self.assertIn("/api/v2/favorite", paths)
        self.assertIn("/api/v2/media?id=0&kind=cover", paths)
        self.assertIn("/api/v2/library/delta?ids=game-00000,game-00001", paths)
        self.assertIn("/api/v2/bigbox/mode", paths)
        # Legacy / placeholder routes must not be queried
        self.assertNotIn("/api/v2/facets", paths)
        self.assertNotIn("/api/v2/library/facets", paths)
        self.assertNotIn("/api/v2/bulk", paths)
        self.assertNotIn("/api/v2/library/bulk", paths)
        self.assertNotIn("/api/v2/import/preview", paths)
        self.assertNotIn("/api/v2/import/apply", paths)

    def test_browser_timings_measure_a_library_this_run_generated(self):
        """--browser must point at the library the read benchmark built, not a write-path size."""
        import tempfile

        seen = {}

        def fake_browser(data_dir, runs=3):
            seen["dir"] = Path(data_dir)
            return {"available": False, "reason": "stub"}

        with tempfile.TemporaryDirectory() as base, \
                mock.patch.object(pb, "generate", lambda size, data_dir: None), \
                mock.patch.object(pb, "benchmark", lambda data_dir, runs=1, memory=False: {"runs": runs}), \
                mock.patch.object(pb, "benchmark_write_path", lambda data_dir, runs=1: {"runs": 0, "error": "stub"}), \
                mock.patch.object(pb, "benchmark_browser", fake_browser), \
                mock.patch.object(sys, "argv", ["perf_bench.py", "--base-dir", base, "--sizes", "1000", "--runs", "1",
                                                "--browser", "--no-gate", "--out", str(Path(base) / "out.json")]):
            pb.main()
        self.assertEqual(seen["dir"], Path(base) / "1000")

    def test_safe_request_failure_returns_error_object(self):
        with mock.patch.object(pb, "_request", side_effect=RuntimeError("connection refused")):
            stats, last_bytes, payload = pb._safe_request("http://127.0.0.1:9999", "tok", "/api/v2/test", runs=2)
        self.assertEqual(stats["runs"], 0)
        self.assertIn("connection refused", stats["error"])
        self.assertIsNone(last_bytes)
        self.assertIsNone(payload)

    def test_check_gates(self):
        passing_results = {
            "10000": {
                "library": {"p95_ms": 150.0, "runs": 3},
                "library_gzip": {"p95_ms": 80.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "single_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 50.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
                "picker_score": {"p95_ms": 100.0, "runs": 3},
                "constellation_build": {"p95_ms": 300.0, "runs": 3},
                "10k_write": {"median_ms": 350.0, "p95_ms": 400.0, "runs": 3},
            },
            "20000": {
                "library": {"p95_ms": 3000.0, "runs": 3},
                "library_gzip": {"p95_ms": 1500.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 3000.0, "runs": 3},
                "single_mutation": {"p95_ms": 3000.0, "runs": 3},
                "filtered_query": {"p95_ms": 1500.0, "runs": 3},
                "facet": {"p95_ms": 1500.0, "runs": 3},
                "picker_score": {"p95_ms": 150.0, "runs": 3},
                "constellation_build": {"p95_ms": 500.0, "runs": 3},
                "20k_write": {"median_ms": 800.0, "p95_ms": 900.0, "runs": 3},
            },
        }
        self.assertEqual(pb._check_gates(passing_results), [])

        failing_results = {
            "10000": {
                "library": {"p95_ms": 2500.0, "runs": 3},
                "library_gzip": {"p95_ms": 80.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "single_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 50.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
                "picker_score": {"p95_ms": 100.0, "runs": 3},
                "constellation_build": {"p95_ms": 300.0, "runs": 3},
                "10k_write": {"median_ms": 350.0, "p95_ms": 400.0, "runs": 3},
            }
        }
        failures = pb._check_gates(failing_results)
        self.assertEqual(len(failures), 1)
        self.assertIn("library.p95_ms", failures[0])

    def test_gates_20k_constants(self):
        self.assertEqual(pb.GATES_20K["library_ms_p95"], 4000.0)
        self.assertEqual(pb.GATES_20K["library_gzip_ms_p95"], 2000.0)
        self.assertEqual(pb.GATES_20K["favorite_mutation_ms_p95"], 4000.0)
        self.assertEqual(pb.GATES_20K["filtered_query_ms_p95"], 2000.0)
        self.assertEqual(pb.GATES_20K["facet_ms_p95"], 2000.0)
        self.assertEqual(pb.GATES_20K["20k_write_ms_p95"], 1000.0)
        self.assertEqual(pb.GATES_20K["picker_score_ms_p95"], 200.0)
        self.assertEqual(pb.GATES_20K["constellation_build_ms_p95"], 1500.0)
        self.assertEqual(pb.GATES_10K["picker_score_ms_p95"], 200.0)
        self.assertEqual(pb.GATES_10K["constellation_build_ms_p95"], 1500.0)

    def _hosted_20k(self, write):
        return {
            "20000": {
                "library": {"p95_ms": 150.0, "runs": 5},
                "library_gzip": {"p95_ms": 80.0, "runs": 5},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 5},
                "single_mutation": {"p95_ms": 3000.0, "runs": 5},
                "filtered_query": {"p95_ms": 50.0, "runs": 5},
                "facet": {"p95_ms": 40.0, "runs": 5},
                "picker_score": {"p95_ms": 100.0, "runs": 5},
                "constellation_build": {"p95_ms": 300.0, "runs": 5},
                "20k_write": write,
            }
        }

    def test_write_gate_uses_median_and_hosted_disk_budget(self):
        # One stalled fsync: p95 is over the old 2500 ms CI line, median is not.
        spike = self._hosted_20k({"median_ms": 582.7, "p95_ms": 2645.9, "runs": 5})
        # Throttled disk: every sample is slow, but still under the 5s hosted budget.
        throttled = self._hosted_20k({"median_ms": 3313.2, "p95_ms": 3313.6, "runs": 5})
        # Sustained past the hosted budget.
        regressed = self._hosted_20k({"median_ms": 6000.0, "p95_ms": 6100.0, "runs": 5})
        saved = os.environ.get("GITHUB_ACTIONS")
        os.environ["GITHUB_ACTIONS"] = "true"
        try:
            self.assertEqual(pb._check_gates(spike), [])
            self.assertEqual(pb._check_gates(throttled), [])
            failures = pb._check_gates(regressed)
            self.assertTrue(any("20k_write.median_ms" in item for item in failures))
            # Dev-machine budget stays 1000 ms, so the 3.3 s disk mode still fails
            # a strict local run. The hosted multiplier is what lets CI through.
            os.environ["OPENBOX_PERF_STRICT"] = "1"
            strict = pb._check_gates(throttled)
            self.assertTrue(any("20k_write.median_ms" in item for item in strict))
        finally:
            os.environ.pop("OPENBOX_PERF_STRICT", None)
            if saved is None:
                os.environ.pop("GITHUB_ACTIONS", None)
            else:
                os.environ["GITHUB_ACTIONS"] = saved

    def test_check_gates_20k_discovery_ops(self):
        slow_discovery = {
            "20000": {
                "library": {"p95_ms": 150.0, "runs": 3},
                "library_gzip": {"p95_ms": 80.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "single_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 50.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
                "picker_score": {"p95_ms": 250.0, "runs": 3},
                "constellation_build": {"p95_ms": 1600.0, "runs": 3},
                "20k_write": {"median_ms": 400.0, "p95_ms": 500.0, "runs": 3},
            }
        }
        failures = pb._check_gates(slow_discovery)
        self.assertTrue(any("picker_score.p95_ms" in item for item in failures))
        self.assertTrue(any("constellation_build.p95_ms" in item for item in failures))

    def test_check_gates_20k_filtered_query(self):
        failing_20k = {
            "20000": {
                "library": {"p95_ms": 150.0, "runs": 3},
                "library_gzip": {"p95_ms": 80.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "single_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 2001.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
                "20k_write": {"median_ms": 400.0, "p95_ms": 500.0, "runs": 3},
            }
        }
        failures = pb._check_gates(failing_20k)
        self.assertTrue(any("filtered_query.p95_ms" in item for item in failures))

    def test_check_gates_10k_only_does_not_require_20k(self):
        only_10k = {
            "10000": {
                "library": {"p95_ms": 150.0, "runs": 3},
                "library_gzip": {"p95_ms": 80.0, "runs": 3},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "single_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 50.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
                "picker_score": {"p95_ms": 100.0, "runs": 3},
                "constellation_build": {"p95_ms": 300.0, "runs": 3},
                "10k_write": {"median_ms": 350.0, "p95_ms": 400.0, "runs": 3},
            }
        }
        self.assertEqual(pb._check_gates(only_10k), [])

    def test_check_gates_rejects_missing_or_failed_measurements(self):
        missing_results = {"10000": {"library": {"p95_ms": 150.0, "runs": 3}}}
        missing_failures = pb._check_gates(missing_results)
        self.assertTrue(any("missing 10,000 games benchmark result: library_gzip" in item for item in missing_failures))

        failed_results = {
            "10000": {
                "library": {"p95_ms": 150.0, "runs": 3},
                "library_gzip": {"runs": 0, "error": "connection refused"},
                "favorite_mutation": {"p95_ms": 300.0, "runs": 3},
                "filtered_query": {"p95_ms": 50.0, "runs": 3},
                "facet": {"p95_ms": 40.0, "runs": 3},
            }
        }
        failed_failures = pb._check_gates(failed_results)
        self.assertTrue(any("library_gzip missing p95_ms" in item for item in failed_failures))


    def test_state_store_dirty_field_path(self):
        import tempfile
        from state_store import JsonStateStore

        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "state.json"
            store = JsonStateStore(store_path)
            initial_state = {
                "games": [
                    {"id": "game-00000", "title": "Game 0", "rating": 3, "play_count": 5},
                    {"id": "game-00001", "title": "Game 1", "rating": 4, "play_count": 10},
                ],
                "settings": {},
                "playlists": [],
            }
            store.save(initial_state)

            # Mutate rating and play_count
            def update_rating(state):
                state["games"][0]["rating"] = 5
                state["games"][0]["play_count"] = 6

            updated = store.update(update_rating)
            self.assertEqual(updated["games"][0]["rating"], 5)
            self.assertEqual(updated["games"][0]["play_count"], 6)
            self.assertEqual(updated["games"][1]["rating"], 4)

            # Verify reloaded state matches committed in-memory update
            reloaded = store.load()
            self.assertEqual(reloaded["games"][0]["rating"], 5)
            self.assertEqual(reloaded["games"][0]["play_count"], 6)

    def test_webapp_state_view_caching(self):
        import tempfile
        import openbox
        from state_store import JsonStateStore
        from webapp_state import load_state_view, STATE_VIEW_CACHE

        with tempfile.TemporaryDirectory() as directory:
            store_path = Path(directory) / "state.json"
            store = JsonStateStore(store_path)
            store.save({"games": [{"id": "game-00000", "title": "Game 0"}], "settings": {}})
            
            old_store = openbox.STATE_STORE
            try:
                openbox.STATE_STORE = store
                STATE_VIEW_CACHE.update({"signature": None, "state": None})
                
                view1 = load_state_view()
                view2 = load_state_view()
                self.assertEqual(view1, view2)
            finally:
                openbox.STATE_STORE = old_store

if __name__ == "__main__":
    unittest.main()
