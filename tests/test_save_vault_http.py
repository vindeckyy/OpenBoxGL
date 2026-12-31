"""HTTP handler tests for Save Vault routes, problem codes, and job lifecycle."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from api_errors import (  # noqa: E402
    BadRequest,
    Conflict,
    GameNotFound,
    PreviewStale,
    VaultGameMismatch,
    VaultNoSaves,
    VaultSnapshotMissing,
)
from handlers import savevault  # noqa: E402
import job_manager  # noqa: E402
from pkg.state.operations import get_operation_service  # noqa: E402
from pkg.state.registry import PROCESS_LOCK, RUNNING, clear_save_ops, release_save_op, try_reserve_save_op  # noqa: E402


class MockHandler:
    def __init__(self):
        self.responses = []

    def send_json(self, status, payload):
        self.responses.append((status, payload))


class SaveVaultHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_file = self.tmp / "data" / "state.json"
        self.data_file.parent.mkdir(parents=True)
        self.save_dir = self.tmp / "saves"
        self.save_dir.mkdir(parents=True)
        (self.save_dir / "save.dat").write_bytes(b"SAVE-STATE-1")
        self.state = {
            "games": [
                {"id": 0, "game_id": "g-1", "name": "Chrono", "platform": "SNES", "save_paths": [str(self.save_dir)]},
                {"id": 1, "game_id": "g-2", "name": "Empty", "platform": "SNES", "save_paths": []},
            ],
            "settings": {"save_management_enabled": True, "save_vault_enabled": True, "save_vault_keep": 5},
        }
        self.jm = job_manager.JobManager(max_workers=1)

    def tearDown(self):
        self.jm.shutdown(wait=True)
        self._tmp.cleanup()

    def _wait_job(self, name: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snap = self.jm.snapshot(name)
            if snap.get("state") in {"done", "partial", "error", "cancelled"}:
                return snap
            time.sleep(0.01)
        self.fail(f"Timed out waiting for job {name}")

    def _run_patches(self):
        return (
            mock.patch.object(savevault, "DATA", self.data_file),
            mock.patch.object(savevault, "load_state_readonly", return_value=self.state),
            mock.patch.object(savevault, "JOB_MANAGER", self.jm),
        )

    def test_snapshot_diff_restore_and_delete_routes(self):
        p1, p2, p3 = self._run_patches()
        with p1, p2, p3:
            h_snap = MockHandler()
            savevault.vault_snapshot(h_snap, {"game_id": "g-1", "trigger": "manual"})
            self.assertEqual(h_snap.responses[0][0], 202)
            job = self._wait_job("save-vault-snapshot:g-1")
            self.assertEqual(job["state"], "done")
            snap_id = job["snapshot_id"]
            snap_op = get_operation_service().get(job["job_id"])
            self.assertEqual(snap_op["current"], 1)
            self.assertEqual(snap_op["total"], 1)
            self.assertEqual(snap_op["message"], "Snapshotting saves")

            h_list = MockHandler()
            savevault.vault_list(h_list, SimpleNamespace(query="game_id=g-1"))
            self.assertEqual(h_list.responses[0][0], 200)
            self.assertEqual(len(h_list.responses[0][1]["snapshots"]), 1)

            h_stat = MockHandler()
            savevault.vault_get_status(h_stat, SimpleNamespace(query="game_id=g-1"))
            self.assertTrue(h_stat.responses[0][1]["enabled"])
            self.assertEqual(h_stat.responses[0][1]["game_snapshots"], 1)

            (self.save_dir / "save.dat").write_bytes(b"SAVE-STATE-2")
            h_diff = MockHandler()
            savevault.vault_diff(h_diff, SimpleNamespace(query=f"game_id=g-1&snapshot_id={snap_id}"))
            self.assertEqual(h_diff.responses[0][1]["counts"]["changed"], 1)

            h_dry = MockHandler()
            savevault.vault_restore(h_dry, {"game_id": "g-1", "snapshot_id": snap_id, "dry_run": True})
            self.assertEqual(h_dry.responses[0][0], 200)
            self.assertTrue(h_dry.responses[0][1]["dry_run"])

            h_restore = MockHandler()
            savevault.vault_restore(h_restore, {"game_id": "g-1", "snapshot_id": snap_id, "dry_run": False})
            self.assertEqual(h_restore.responses[0][0], 202)
            r_job = self._wait_job("save-vault-restore:g-1")
            self.assertEqual(r_job["state"], "done")
            self.assertEqual((self.save_dir / "save.dat").read_bytes(), b"SAVE-STATE-1")

            h_del = MockHandler()
            savevault.vault_delete(h_del, {"game_id": "g-1", "snapshot_id": snap_id})
            self.assertTrue(h_del.responses[0][1]["deleted"])

    def test_error_codes_and_disabled_settings_gates(self):
        p1, p2, p3 = self._run_patches()
        with p1, p2, p3:
            with self.assertRaises(VaultNoSaves) as err_ns:
                savevault.vault_snapshot(MockHandler(), {"game_id": "g-2"})
            self.assertEqual(err_ns.exception.code, "NO_SAVES")

            with self.assertRaises(GameNotFound):
                savevault.vault_list(MockHandler(), SimpleNamespace(query="game_id=missing"))

            with self.assertRaises(VaultSnapshotMissing) as err_miss:
                savevault.vault_diff(MockHandler(), SimpleNamespace(query="game_id=g-1&snapshot_id=snap-nope"))
            self.assertEqual(err_miss.exception.code, "VAULT_SNAPSHOT_MISSING")

            # Disable automatic vault snapshots while keeping manual allowed
            self.state["settings"]["save_vault_enabled"] = False
            with self.assertRaises(BadRequest):
                savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "auto"})

            # Turn save management completely off
            self.state["settings"]["save_management_enabled"] = False
            h_list = MockHandler()
            savevault.vault_list(h_list, SimpleNamespace(query=""))
            self.assertFalse(h_list.responses[0][1]["enabled"])
            h_stat = MockHandler()
            savevault.vault_get_status(h_stat, SimpleNamespace(query=""))
            self.assertFalse(h_stat.responses[0][1]["enabled"])
            with self.assertRaises(BadRequest):
                savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "manual"})

            self.state["settings"]["save_management_enabled"] = True
            with self.assertRaises(VaultGameMismatch) as err_mismatch:
                h_snap = MockHandler()
                savevault.vault_snapshot(h_snap, {"game_id": "g-1"})
                job = self._wait_job("save-vault-snapshot:g-1")
                snap_id = job["snapshot_id"]
                savevault.vault_delete(MockHandler(), {"game_id": "g-2", "snapshot_id": snap_id})
            self.assertEqual(err_mismatch.exception.code, "VAULT_GAME_MISMATCH")

            # Input validation branches across handlers
            with self.assertRaises(BadRequest):
                savevault.vault_snapshot(MockHandler(), "bad")  # type: ignore[arg-type]
            with self.assertRaises(BadRequest):
                savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "bogus"})
            with self.assertRaises(BadRequest):
                savevault.vault_diff(MockHandler(), SimpleNamespace(query="game_id=g-1"))
            with self.assertRaises(BadRequest):
                savevault.vault_restore(MockHandler(), "bad")  # type: ignore[arg-type]
            with self.assertRaises(BadRequest):
                savevault.vault_restore(MockHandler(), {"game_id": "g-1"})
            with self.assertRaises(BadRequest):
                savevault.vault_delete(MockHandler(), "bad")  # type: ignore[arg-type]
            with self.assertRaises(BadRequest):
                savevault.vault_delete(MockHandler(), {})

    def test_launch_id_filter_skip_safety_stale_preview_and_active_exclusion(self):
        clear_save_ops()
        self.addCleanup(clear_save_ops)
        p1, p2, p3 = self._run_patches()
        with p1, p2, p3:
            # Manual snapshot has no launch_id
            h_man = MockHandler()
            savevault.vault_snapshot(h_man, {"game_id": "g-1", "trigger": "manual"})
            self._wait_job("save-vault-snapshot:g-1")

            # Close-triggered snapshot records launch_id when history is enabled
            h_close = MockHandler()
            savevault.vault_snapshot(
                h_close,
                {"game_id": "g-1", "trigger": "session_close", "launch_id": "lid-exact-9"},
            )
            c_job = self._wait_job("save-vault-snapshot:g-1")
            snap_id = c_job["snapshot_id"]
            self.assertEqual(c_job.get("launch_id"), "lid-exact-9")

            # Strict launch_id query matches ONLY the exact (game_id, launch_id) pair
            h_match = MockHandler()
            savevault.vault_list(h_match, SimpleNamespace(query="game_id=g-1&launch_id=lid-exact-9"))
            self.assertEqual([s["id"] for s in h_match.responses[0][1]["snapshots"]], [snap_id])

            h_miss = MockHandler()
            savevault.vault_list(h_miss, SimpleNamespace(query="game_id=g-1&launch_id=lid-other"))
            self.assertEqual(h_miss.responses[0][1]["snapshots"], [])

            # Mutate live file and dry-run preview
            (self.save_dir / "save.dat").write_bytes(b"MUTATED-LIVE")
            h_dry = MockHandler()
            savevault.vault_restore(h_dry, {"game_id": "g-1", "snapshot_id": snap_id, "dry_run": True})
            dry = h_dry.responses[0][1]
            self.assertTrue(dry["would_change"])
            digest = dry["preview_digest"]
            self.assertTrue(digest)

            # skip_safety=True rejected when live files would change
            with self.assertRaises(BadRequest):
                savevault.vault_restore(
                    MockHandler(),
                    {
                        "game_id": "g-1",
                        "snapshot_id": snap_id,
                        "dry_run": False,
                        "skip_safety": True,
                        "expected_preview_digest": digest,
                    },
                )

            # Stale preview_digest rejected with PreviewStale (409)
            with self.assertRaises(PreviewStale) as err_stale:
                savevault.vault_restore(
                    MockHandler(),
                    {
                        "game_id": "g-1",
                        "snapshot_id": snap_id,
                        "dry_run": False,
                        "expected_preview_digest": "wrong-digest",
                    },
                )
            self.assertEqual(err_stale.exception.code, "PREVIEW_STALE")

            # Active running session blocks real restore (409) while dry-run stays read-only
            with PROCESS_LOCK:
                RUNNING["lid-live"] = {"stable_game_id": "g-1"}
            try:
                with self.assertRaises(Conflict) as err_run:
                    savevault.vault_restore(
                        MockHandler(),
                        {
                            "game_id": "g-1",
                            "snapshot_id": snap_id,
                            "dry_run": False,
                            "expected_preview_digest": digest,
                        },
                    )
                self.assertEqual(err_run.exception.code, "SAVE_OPERATION_CONFLICT")
                h_dry2 = MockHandler()
                savevault.vault_restore(h_dry2, {"game_id": "g-1", "snapshot_id": snap_id, "dry_run": True})
                self.assertEqual(h_dry2.responses[0][0], 200)
            finally:
                with PROCESS_LOCK:
                    RUNNING.pop("lid-live", None)

            # Competing finalization blocks restore while reservation is held
            tok, conflict = try_reserve_save_op("g-1", "finalizing_backup", launch_id="lid-fin", label="Finishing backup")
            self.assertIsNone(conflict)
            try:
                with self.assertRaises(Conflict) as err_fin:
                    savevault.vault_restore(
                        MockHandler(),
                        {
                            "game_id": "g-1",
                            "snapshot_id": snap_id,
                            "dry_run": False,
                            "expected_preview_digest": digest,
                        },
                    )
                self.assertEqual(err_fin.exception.code, "SAVE_OPERATION_IN_PROGRESS")
            finally:
                release_save_op("g-1", tok)

            # Real restore succeeds after reservation released, restoring exact bytes & preserving safety snapshot
            h_res = MockHandler()
            savevault.vault_restore(
                h_res,
                {
                    "game_id": "g-1",
                    "snapshot_id": snap_id,
                    "dry_run": False,
                    "expected_preview_digest": digest,
                },
            )
            self.assertEqual(h_res.responses[0][0], 202)
            r_job = self._wait_job("save-vault-restore:g-1")
            self.assertEqual(r_job["state"], "done")
            self.assertEqual(r_job["counts"]["restored"], 1)
            self.assertEqual(r_job["counts"]["error"], 0)
            self.assertIsNotNone(r_job["safety_snapshot_id"])
            res_op = get_operation_service().get(r_job["job_id"])
            self.assertEqual(res_op["current"], 1)
            self.assertEqual(res_op["total"], 1)
            self.assertEqual(res_op["message"], "Restoring saves")
            self.assertEqual((self.save_dir / "save.dat").read_bytes(), b"SAVE-STATE-1")

    def test_reused_job_releases_the_save_op_reservation(self):
        """A reused job never runs the worker, so only `on_unscheduled` frees it."""
        clear_save_ops()
        reused = {"state": "running", "job_id": "job-existing"}
        calls = {}

        def fake_submit(name, worker, **kwargs):
            calls["name"] = name
            calls["on_unscheduled"] = kwargs.get("on_unscheduled")
            self.assertIsNotNone(kwargs.get("on_unscheduled"), "submit needs on_unscheduled")
            kwargs["on_unscheduled"]()
            return dict(reused)

        p1, p2, _p3 = self._run_patches()
        with p1, p2, _p3, mock.patch.object(
            savevault, "JOB_MANAGER", SimpleNamespace(submit=fake_submit)
        ), mock.patch.object(
            savevault, "diff_snapshot", return_value={"would_change": False}
        ):
            handler = MockHandler()
            savevault.vault_restore(
                handler, {"game_id": "g-1", "snapshot_id": "snap-1", "dry_run": False}
            )
            self.assertEqual(handler.responses[0][0], 202)
            self.assertEqual(calls["name"], "save-vault-restore:g-1")
            # The reservation must be gone: a later save op for this game is free.
            token, conflict = try_reserve_save_op("g-1", "restoring_saves")
            self.assertIsNone(conflict)
            self.assertIsNotNone(token)
            release_save_op("g-1", token)

            snapshot_calls = []
            def snapshot_submit(name, worker, **kwargs):
                snapshot_calls.append((name, kwargs.get("on_unscheduled")))
                kwargs["on_unscheduled"]()
                return {"state": "running", "job_id": "job-existing-2"}

            with mock.patch.object(
                savevault, "JOB_MANAGER", SimpleNamespace(submit=snapshot_submit)
            ):
                savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "manual"})
            self.assertEqual(snapshot_calls[0][0], "save-vault-snapshot:g-1")
            token, conflict = try_reserve_save_op("g-1", "manual_backup")
            self.assertIsNone(conflict)
            release_save_op("g-1", token)
        clear_save_ops()

    def test_restore_game_saves_rejects_a_missing_null_or_blank_backup(self):
        """PC-120: ``payload["backup"]`` raised KeyError and ``str(None)`` became "None"."""
        from handlers.data import DataHandlers

        class FakeDataHandler(DataHandlers):
            def __init__(self):
                self.responses = []

            def _save_management_off(self):
                return False

            def send_json(self, status, payload):
                self.responses.append((status, payload))

        handler = FakeDataHandler()
        with mock.patch("handlers.data.load_state", return_value=self.state):
            for payload in (
                {"game_id": "g-1"},
                {"game_id": "g-1", "backup": None},
                {"game_id": "g-1", "backup": "   "},
            ):
                with self.subTest(payload=payload):
                    with self.assertRaises(BadRequest) as raised:
                        handler.restore_game_saves(payload)
                    self.assertIn("backup", str(raised.exception))

    def test_large_restore_result_over_64kib_preserves_counts_failure_sample_and_partial_state(self):
        import json as _json

        files = [
            {
                "path": f"/saves/long/dir/slot_{i:04d}.sav",
                "relpath": f"slot_{i:04d}.sav",
                "status": "error" if i % 60 == 0 else "restored",
                "error": f"Disk full writing slot_{i:04d}.sav" if i % 60 == 0 else "",
            }
            for i in range(1400)
        ]
        raw = {
            "snapshot_id": "snap-big",
            "safety_snapshot_id": "snap-safe-1",
            "partial_failure": True,
            "files": files,
            "counts": {"restored": 1376, "unchanged": 0, "removed": 0, "error": 24},
        }
        self.assertGreater(len(_json.dumps(raw).encode("utf-8")), job_manager.MAX_JOB_RESULT_BYTES)
        bounded = job_manager._bounded_result(raw)
        self.assertLessEqual(len(_json.dumps(bounded).encode("utf-8")), job_manager.MAX_JOB_RESULT_BYTES)
        self.assertTrue(bounded["truncated"])
        self.assertTrue(bounded["result_truncated"])
        self.assertEqual(bounded["counts"]["error"], 24)
        self.assertEqual(bounded["counts"]["restored"], 1376)
        self.assertEqual(bounded["safety_snapshot_id"], "snap-safe-1")
        self.assertEqual(len(bounded["failure_sample"]), 24)

        self.jm.submit("save-vault-restore:g-big", lambda _ctx: raw)
        finished = self._wait_job("save-vault-restore:g-big")
        op = get_operation_service().get(finished["job_id"])
        self.assertEqual(op["state"], "partial")
        self.assertEqual(op["result"]["counts"]["error"], 24)
        self.assertEqual(op["result"]["safety_snapshot_id"], "snap-safe-1")
        self.assertTrue(op["result"]["truncated"])

        # Cancelled mid-write restore preserves safety_snapshot_id, counts, failure_sample, cancelled=True
        import threading
        started = threading.Event()

        def _cancelled_restore(ctx):
            started.set()
            deadline = time.monotonic() + 3.0
            while not ctx.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            return {
                "snapshot_id": "snap-1",
                "safety_snapshot_id": "snap-safe-cancel",
                "cancelled": True,
                "counts": {"restored": 2, "unchanged": 0, "removed": 0, "error": 1},
                "failure_sample": [{"relpath": "slot2.sav", "error": "interrupted"}],
            }

        sub_cancel = self.jm.submit("save-vault-restore:g-cancel-mid", _cancelled_restore)
        self.assertTrue(started.wait(2.0))
        self.jm.cancel_by_id(sub_cancel["job_id"])
        fin_cancel = self._wait_job("save-vault-restore:g-cancel-mid")
        self.assertEqual(fin_cancel["state"], "cancelled")
        op_cancel = get_operation_service().get(sub_cancel["job_id"])
        self.assertEqual(op_cancel["state"], "cancelled")
        self.assertTrue(op_cancel["result"]["cancelled"])
        self.assertEqual(op_cancel["result"]["safety_snapshot_id"], "snap-safe-cancel")
        self.assertEqual(op_cancel["result"]["counts"]["restored"], 2)
        self.assertEqual(op_cancel["result"]["counts"]["error"], 1)
        self.assertEqual(op_cancel["result"]["failure_sample"][0]["relpath"], "slot2.sav")

    def test_bounded_result_operations_registry_and_data_handler_edge_cases(self):
        from handlers.data import DataHandlers
        from pkg.state.operations import _normalize_result
        from pkg.state.registry import (
            _running_matches_game_locked,
            active_save_op,
            attach_save_op_job,
            release_save_op,
            try_reserve_save_op,
        )

        clear_save_ops()
        self.addCleanup(clear_save_ops)

        # Registry empty-id guards
        self.assertFalse(_running_matches_game_locked(""))
        self.assertEqual(try_reserve_save_op("", "manual_backup")[0], None)
        attach_save_op_job("", 1, "j1")
        release_save_op("", 1)
        self.assertIsNone(active_save_op(""))

        # _normalize_result ignores bad ints gracefully
        norm = _normalize_result({"added": "not-an-int", "counts": {"ok": 2, "bad": "nope"}})
        self.assertNotIn("added", norm)
        self.assertEqual(norm["counts"], {"ok": 2})

        # _bounded_result handles truncation, bool/invalid counts, string failure_sample,
        # >25 error files, dict errors, int counters, dict error, and budget trimming
        huge_pad = "X" * 70000
        res1 = job_manager._bounded_result({
            "counts": {"restored": 5, "flag": True, "bad": "x"},
            "failure_sample": ["A" * 300, {"relpath": "f.sav", "error": "B" * 300}],
            "added": 3,
            "files": 10,
            "error": "E" * 600,
            "pad": huge_pad,
        })
        self.assertEqual(res1["counts"], {"restored": 5})
        self.assertEqual(res1["added"], 3)
        self.assertEqual(res1["files"], 10)
        self.assertTrue(res1["failure_sample"][0].endswith("…"))
        self.assertTrue(res1["truncated"])

        many_files = [{"path": f"/p/{i}", "relpath": f"r{i}", "status": "error", "error": "err"} for i in range(40)]
        res2 = job_manager._bounded_result({
            "files": many_files,
            "error": {"code": "X", "message": "dict err"},
            "pad": huge_pad,
        })
        self.assertEqual(len(res2["failure_sample"]), job_manager.MAX_FAILURE_SAMPLE_ITEMS)
        self.assertEqual(res2["error"]["code"], "X")

        res3 = job_manager._bounded_result({
            "errors": ["plain err", {"path": "/p", "message": "dict msg"}],
            "pad": huge_pad,
        })
        self.assertEqual(len(res3["failure_sample"]), 2)

        # Force budget-trim loop when MAX_JOB_RESULT_BYTES is tiny
        with mock.patch.object(job_manager, "MAX_JOB_RESULT_BYTES", 120):
            res_tiny = job_manager._bounded_result({
                "counts": {"error": 2},
                "failure_sample": ["one" * 30, "two" * 30],
                "error": "long error " * 20,
                "reason": "long reason " * 20,
                "pad": "z" * 400,
            })
            self.assertTrue(res_tiny["truncated"])
            self.assertNotIn("failure_sample", res_tiny)

        # savevault status shows active_operation + snapshot conflict + submit-failure cleanup
        p1, p2, p3 = self._run_patches()
        with p1, p2, p3:
            tok, conflict = try_reserve_save_op("g-1", "finalizing_backup", launch_id="lid-act", label="Finishing backup")
            self.assertIsNone(conflict)
            try:
                h_st = MockHandler()
                savevault.vault_get_status(h_st, SimpleNamespace(query="game_id=g-1"))
                self.assertEqual(h_st.responses[0][1]["active_operation"]["kind"], "finalizing_backup")
                with self.assertRaises(Conflict):
                    savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "manual"})
            finally:
                release_save_op("g-1", tok)

            # Submit error cleans up reservation on both snapshot and restore
            snap_ok = savevault.create_snapshot(self.data_file.parent, self.state["games"][0], trigger="manual")
            with mock.patch.object(self.jm, "submit", side_effect=RuntimeError("queue full")):
                with self.assertRaises(RuntimeError):
                    savevault.vault_snapshot(MockHandler(), {"game_id": "g-1", "trigger": "manual"})
                self.assertIsNone(active_save_op("g-1"))
                with self.assertRaises(RuntimeError):
                    savevault.vault_restore(MockHandler(), {"game_id": "g-1", "snapshot_id": snap_ok["snapshot_id"], "dry_run": False})
                self.assertIsNone(active_save_op("g-1"))

        # handlers/data.py backup_game_saves & restore_game_saves reservation conflicts & cleanups
        class FakeDataHandler(DataHandlers):
            def __init__(self):
                self.responses = []
            def _save_management_off(self):
                return False
            def send_json(self, status, payload):
                self.responses.append((status, payload))

        dh = FakeDataHandler()
        with (
            mock.patch("handlers.data.load_state", return_value=self.state),
            mock.patch("handlers.data.DATA", self.data_file),
            mock.patch("handlers.data.JOB_MANAGER", self.jm),
        ):
            tok, _ = try_reserve_save_op("g-1", "finalizing_backup", label="Finishing backup")
            try:
                with self.assertRaises(Conflict):
                    dh.backup_game_saves({"game_id": "g-1"})
                with self.assertRaises(Conflict):
                    dh.restore_game_saves({"game_id": "g-1", "backup": "b.zip", "dry_run": False})
            finally:
                release_save_op("g-1", tok)

            # backup submit failure releases reservation
            with mock.patch.object(self.jm, "submit", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    dh.backup_game_saves({"game_id": "g-1"})
                self.assertIsNone(active_save_op("g-1"))

            # restore preview error, conflict 409, submit failure, and success (dict + archive)
            with mock.patch("handlers.data.preview_restore", side_effect=OSError("bad zip")):
                with self.assertRaises(BadRequest):
                    dh.restore_game_saves({"game_id": "g-1", "backup": "bad.zip", "dry_run": False})
                self.assertIsNone(active_save_op("g-1"))

            dh_conf = FakeDataHandler()
            with mock.patch("handlers.data.preview_restore", return_value={"conflict": True}):
                dh_conf.restore_game_saves({"game_id": "g-1", "backup": "c.zip", "dry_run": False})
                self.assertEqual(dh_conf.responses[0][0], 409)
                self.assertIsNone(active_save_op("g-1"))

            with (
                mock.patch("handlers.data.preview_restore", return_value={"conflict": False}),
                mock.patch.object(self.jm, "submit", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaises(RuntimeError):
                    dh.restore_game_saves({"game_id": "g-1", "backup": "ok.zip", "dry_run": False})
                self.assertIsNone(active_save_op("g-1"))

            # Successful dry-run dict & real restore archive name
            dh_dry = FakeDataHandler()
            with mock.patch("handlers.data.restore_saves", return_value={"dry_run": True}):
                dh_dry.restore_game_saves({"game_id": "g-1", "backup": "ok.zip", "dry_run": True})
                j_dry = self._wait_job("saves-restore:g-1")
                self.assertTrue(j_dry["dry_run"])

            dh_real = FakeDataHandler()
            with (
                mock.patch("handlers.data.preview_restore", return_value={"conflict": False}),
                mock.patch("handlers.data.restore_saves", return_value=SimpleNamespace(name="ok.zip")),
            ):
                dh_real.restore_game_saves({"game_id": "g-1", "backup": "ok.zip", "dry_run": False})
                j_real = self._wait_job("saves-restore:g-1")
                self.assertEqual(j_real["restored"], "ok.zip")
                self.assertIsNone(active_save_op("g-1"))


if __name__ == "__main__":
    unittest.main()
