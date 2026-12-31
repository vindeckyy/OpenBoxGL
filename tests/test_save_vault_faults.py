"""Fault-injection tests for Save Vault mid-copy crashes and restore integrity."""

from __future__ import annotations

import errno
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from api_errors import Conflict, PreviewStale, VaultPathEscape, VaultSafetySnapshotFailed  # noqa: E402
from pkg.parity import parity_save_vault as sv  # noqa: E402


class SaveVaultFaultTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.data_dir = self.tmp / "data"
        self.data_dir.mkdir(parents=True)
        self.save_dir = self.tmp / "saves"
        self.save_dir.mkdir(parents=True)
        (self.save_dir / "a.srm").write_bytes(b"ALPHA")
        (self.save_dir / "b.srm").write_bytes(b"BETA")
        self.game = {"game_id": "g-fault", "name": "FaultGame", "platform": "GBA", "save_paths": [str(self.save_dir)]}

    def tearDown(self):
        self._tmp.cleanup()

    def test_mid_copy_disk_full_cleans_staging_and_leaves_index_intact(self):
        real_copy = sv._copy_with_sha256
        calls = {"n": 0}

        def flaky_copy(src, dest, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_copy(src, dest, *args, **kwargs)

        with mock.patch.object(sv, "_copy_with_sha256", side_effect=flaky_copy):
            with self.assertRaises(OSError):
                sv.create_snapshot(self.data_dir, self.game, trigger="manual")

        self.assertEqual(sv.list_snapshots(self.data_dir), [])
        game_dir = sv.vault_dir_for(self.data_dir) / sv.game_vault_key(self.game)
        leftovers = list(game_dir.glob(".staging-*")) if game_dir.exists() else []
        self.assertEqual(leftovers, [])

    def test_failed_safety_snapshot_aborts_restore_before_mutating_live_saves(self):
        created = sv.create_snapshot(self.data_dir, self.game, trigger="manual")
        snap_id = created["snapshot_id"]
        (self.save_dir / "a.srm").write_bytes(b"LIVE-PROGRESS")

        with mock.patch.object(sv, "create_snapshot", side_effect=OSError("disk error")):
            with self.assertRaises(VaultSafetySnapshotFailed) as raised:
                sv.restore_snapshot(self.data_dir, self.game, snap_id)
        self.assertEqual(raised.exception.code, "VAULT_SAFETY_SNAPSHOT_FAILED")
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"LIVE-PROGRESS")

    def test_restore_detects_missing_and_corrupted_snapshot_payloads(self):
        created = sv.create_snapshot(self.data_dir, self.game, trigger="manual")
        snap_id = created["snapshot_id"]
        index = sv.load_index(self.data_dir)
        entry = index["snapshots"][0]
        snap_dir = sv.vault_dir_for(self.data_dir) / entry["game_key"] / entry["folder"]

        # Corrupt one archived file and delete the other archived file
        manifest = json.loads((snap_dir / sv.SNAPSHOT_FILE_NAME).read_text(encoding="utf-8"))
        first_payload = snap_dir / manifest["files"][0]["archive_rel"]
        second_payload = snap_dir / manifest["files"][1]["archive_rel"]
        first_payload.write_bytes(b"CORRUPTED")
        second_payload.unlink()

        (self.save_dir / "a.srm").write_bytes(b"ORIGINAL-A")
        (self.save_dir / "b.srm").write_bytes(b"ORIGINAL-B")

        res = sv.restore_snapshot(self.data_dir, self.game, snap_id)
        self.assertEqual(res["counts"]["error"], 2)
        self.assertEqual(res["counts"]["restored"], 0)
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"ORIGINAL-A")
        self.assertEqual((self.save_dir / "b.srm").read_bytes(), b"ORIGINAL-B")

    def test_corrupt_last_file_prechecks_before_modifying_earlier_files(self):
        created = sv.create_snapshot(self.data_dir, self.game, trigger="manual")
        snap_id = created["snapshot_id"]
        index = sv.load_index(self.data_dir)
        entry = index["snapshots"][0]
        snap_dir = sv.vault_dir_for(self.data_dir) / entry["game_key"] / entry["folder"]
        manifest = json.loads((snap_dir / sv.SNAPSHOT_FILE_NAME).read_text(encoding="utf-8"))
        # Leave a.srm valid, corrupt ONLY the last file b.srm
        last_item = [f for f in manifest["files"] if f["relpath"] == "b.srm"][0]
        (snap_dir / last_item["archive_rel"]).write_bytes(b"CORRUPT-LAST")

        (self.save_dir / "a.srm").write_bytes(b"LIVE-A")
        (self.save_dir / "b.srm").write_bytes(b"LIVE-B")

        res = sv.restore_snapshot(self.data_dir, self.game, snap_id)
        self.assertTrue(res["precheck_failed"])
        self.assertEqual(res["counts"]["restored"], 0)
        self.assertEqual(res["counts"]["error"], 1)
        self.assertIsNone(res["safety_snapshot_id"])
        # a.srm MUST NOT have been overwritten!
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"LIVE-A")
        self.assertEqual((self.save_dir / "b.srm").read_bytes(), b"LIVE-B")

    def test_changed_root_stale_preview_cancellation_and_launch_id_rebuild(self):
        created = sv.create_snapshot(
            self.data_dir,
            self.game,
            trigger="session_close",
            include_shared=False,
            launch_id="lid-fault-42",
        )
        snap_id = created["snapshot_id"]

        # Corrupt index and verify rebuild preserves launch_id and strict join works
        (sv.vault_dir_for(self.data_dir) / sv.INDEX_FILE_NAME).write_text("{bad", encoding="utf-8")
        matched = sv.find_snapshot_for_launch(self.data_dir, "g-fault", "lid-fault-42")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], snap_id)
        self.assertIsNone(sv.find_snapshot_for_launch(self.data_dir, "g-other", "lid-fault-42"))
        self.assertIsNone(sv.find_snapshot_for_launch(self.data_dir, "g-fault", "lid-other"))

        # Changed root must fail before touching files
        moved_game = dict(self.game)
        other_dir = self.tmp / "other_saves"
        other_dir.mkdir()
        moved_game["save_paths"] = [str(other_dir)]
        with self.assertRaises(VaultPathEscape):
            sv.restore_snapshot(self.data_dir, moved_game, snap_id)

        # Stale preview_digest must abort before creating safety snapshot
        (self.save_dir / "a.srm").write_bytes(b"LIVE-V2")
        dry = sv.restore_snapshot(self.data_dir, self.game, snap_id, dry_run=True)
        (self.save_dir / "a.srm").write_bytes(b"LIVE-V3")
        with self.assertRaises(PreviewStale):
            sv.restore_snapshot(
                self.data_dir,
                self.game,
                snap_id,
                expected_preview_digest=dry["preview_digest"],
            )
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"LIVE-V3")

        # Cancelled snapshot leaves zero committed snapshots & zero staging dirs
        cancel = mock.Mock(is_set=lambda: True)
        with self.assertRaises(Conflict):
            sv.create_snapshot(self.data_dir, self.game, trigger="session_close", cancel_event=cancel)
        game_dir = sv.vault_dir_for(self.data_dir) / sv.game_vault_key(self.game)
        self.assertEqual(list(game_dir.glob(".staging-*")), [])

    def test_partial_io_write_error_retains_safety_snapshot_and_reports_failed_file(self):
        created = sv.create_snapshot(self.data_dir, self.game, trigger="manual")
        snap_id = created["snapshot_id"]
        (self.save_dir / "a.srm").write_bytes(b"LIVE-A")
        (self.save_dir / "b.srm").write_bytes(b"LIVE-B")

        real_copy = sv._copy_with_sha256
        calls = {"n": 0}

        def fail_second_restore_write(src, dest, *args, **kwargs):
            # Ignore safety snapshot writes (dest inside save-vault)
            if sv.VAULT_DIR_NAME not in str(dest):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
            return real_copy(src, dest, *args, **kwargs)

        with mock.patch.object(sv, "_copy_with_sha256", side_effect=fail_second_restore_write):
            res = sv.restore_snapshot(self.data_dir, self.game, snap_id)

        self.assertTrue(res["partial_failure"])
        self.assertEqual(res["counts"]["restored"], 1)
        self.assertEqual(res["counts"]["error"], 1)
        self.assertIsNotNone(res["safety_snapshot_id"])
        self.assertEqual(res["failure_sample"][0]["relpath"], "b.srm")
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"ALPHA")
        self.assertEqual((self.save_dir / "b.srm").read_bytes(), b"LIVE-B")

        # Retained safety snapshot can recover original live bytes!
        recovered = sv.restore_snapshot(self.data_dir, self.game, res["safety_snapshot_id"], skip_safety=True)
        self.assertEqual(recovered["counts"]["error"], 0)
        self.assertEqual((self.save_dir / "a.srm").read_bytes(), b"LIVE-A")
        self.assertEqual((self.save_dir / "b.srm").read_bytes(), b"LIVE-B")

    def test_cancel_verification_auto_pass_and_edge_branches(self):
        import os
        import threading
        from unittest import mock
        from api_errors import Conflict, VaultPathEscape, VaultSafetySnapshotFailed
        from pkg.state.registry import clear_save_ops, release_save_op, try_reserve_save_op

        clear_save_ops()
        self.addCleanup(clear_save_ops)

        # list_snapshots / find_snapshot_for_launch empty guards
        self.assertEqual(sv.list_snapshots(self.data_dir, game_id="", launch_id="lid-x"), [])
        self.assertIsNone(sv.find_snapshot_for_launch(self.data_dir, "", "lid-x"))
        self.assertIsNone(sv.find_snapshot_for_launch(self.data_dir, "g-fault", ""))

        # create_snapshot cancel at three checkpoints (before copy, after copy, before commit)
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Conflict):
            sv.create_snapshot(self.data_dir, self.game, trigger="manual", cancel_event=ev)

        calls = {"n": 0}
        class StepCancel:
            def __init__(self, trigger_on):
                self.trigger_on = trigger_on
                self.n = 0
            def is_set(self):
                self.n += 1
                return self.n >= self.trigger_on

        with self.assertRaises(Conflict):
            sv.create_snapshot(self.data_dir, self.game, trigger="manual", cancel_event=StepCancel(3))
        with self.assertRaises(Conflict):
            sv.create_snapshot(self.data_dir, self.game, trigger="manual", cancel_event=StepCancel(4))

        # Valid snapshot for verification & restore edge cases
        snap = sv.create_snapshot(self.data_dir, self.game, trigger="manual")
        snap_id = snap["snapshot_id"]

        # _verify_manifest_roots_match_game invalid manifests & discovered candidate fallback
        with self.assertRaises(VaultPathEscape):
            sv._verify_manifest_roots_match_game(self.game, {"roots": []})
        with self.assertRaises(VaultPathEscape):
            sv._verify_manifest_roots_match_game(self.game, {"roots": ["bad"]})
        with self.assertRaises(VaultPathEscape):
            sv._verify_manifest_roots_match_game(self.game, {"roots": [{"path": ""}]})
        with mock.patch.object(sv, "discover_save_paths", return_value=[{"path": ""}, {"path": str(self.save_dir)}]):
            sv._current_allowed_save_roots(self.game)
        with (
            mock.patch.object(sv, "discover_save_paths", return_value=[{"path": "/symlink-target"}]),
            mock.patch.object(sv, "_reject_symlinks", side_effect=[None, VaultPathEscape("symlink")]),
        ):
            sv._current_allowed_save_roots(self.game)

        # _verify_snapshot_on_disk failure modes: missing files list, path escape, missing file, bad checksum
        with mock.patch.object(sv, "_locate_snapshot", return_value=({}, self.data_dir / "save-vault", {"files": "bad"})):
            with self.assertRaises(VaultSafetySnapshotFailed):
                sv._verify_snapshot_on_disk(self.data_dir, self.game, snap_id)
        with mock.patch.object(sv, "_locate_snapshot", return_value=({}, self.data_dir / "save-vault", {"files": [{"archive_rel": "files/r0/a.srm"}]})):
            with mock.patch.object(sv, "_validate_relpath"):
                with mock.patch.object(sv, "_locate_snapshot", return_value=({}, self.data_dir / "save-vault", {"files": [{"archive_rel": "../escape"}]})):
                    with self.assertRaises(VaultSafetySnapshotFailed):
                        sv._verify_snapshot_on_disk(self.data_dir, self.game, snap_id)
        _, snap_dir, manifest = sv._locate_snapshot(self.data_dir, self.game, snap_id)
        target_blob = snap_dir / manifest["files"][0]["archive_rel"]
        orig_blob = target_blob.read_bytes()
        target_blob.write_bytes(b"CORRUPT-SAFETY")
        with self.assertRaises(VaultSafetySnapshotFailed):
            sv._verify_snapshot_on_disk(self.data_dir, self.game, snap_id)
        target_blob.unlink()
        with self.assertRaises(VaultSafetySnapshotFailed):
            sv._verify_snapshot_on_disk(self.data_dir, self.game, snap_id)
        target_blob.write_bytes(orig_blob)

        # Single-file root diff with extra removed file
        single_file = self.tmp / "single.sav"
        single_file.write_bytes(b"S1")
        g_single = {"game_id": "g-single", "name": "Single", "platform": "PC", "save_paths": [str(single_file)]}
        s_single = sv.create_snapshot(self.data_dir, g_single, trigger="manual")
        _, sd_single, m_single = sv._locate_snapshot(self.data_dir, g_single, s_single["snapshot_id"])
        m_single["files"] = []
        (sd_single / sv.SNAPSHOT_FILE_NAME).write_text(__import__("json").dumps(m_single), encoding="utf-8")
        diff_single = sv.diff_snapshot(self.data_dir, g_single, s_single["snapshot_id"], include_removals=True)
        self.assertEqual(diff_single["counts"]["removed"], 1)

        # restore_snapshot pre-write cancel, mid-write cancel, and safety snapshot empty-ID abort
        with self.assertRaises(Conflict):
            sv.restore_snapshot(self.data_dir, self.game, snap_id, cancel_event=ev)
        (self.save_dir / "a.srm").write_bytes(b"MODIFIED-A")
        with mock.patch.object(sv, "create_snapshot", return_value={}):
            with self.assertRaises(VaultSafetySnapshotFailed):
                sv.restore_snapshot(self.data_dir, self.game, snap_id)

        # Mid-write cancel and mid-removal cancel + removal error
        (self.save_dir / "extra.srm").write_bytes(b"EXTRA")
        cancel_after = StepCancel(2)
        res_cancel = sv.restore_snapshot(self.data_dir, self.game, snap_id, skip_safety=True, cancel_event=cancel_after)
        self.assertTrue(res_cancel["cancelled"])
        cancel_rem = StepCancel(4)
        res_rem_cancel = sv.restore_snapshot(
            self.data_dir, self.game, snap_id, skip_safety=True, include_removals=True, cancel_event=cancel_rem
        )
        self.assertTrue(res_rem_cancel["cancelled"])

        # Removal OSError populates failure_sample
        with mock.patch.object(Path, "unlink", side_effect=OSError("cannot unlink")):
            res_rem_err = sv.restore_snapshot(
                self.data_dir, self.game, snap_id, skip_safety=True, include_removals=True
            )
            self.assertGreaterEqual(res_rem_err["counts"]["error"], 1)
            self.assertTrue(res_rem_err["failure_sample"])

        # Symlink destination is rejected before modifying any files
        if os.name != "nt":
            sym_b = self.save_dir / "b.srm"
            sym_b.unlink()
            sym_b.symlink_to(self.save_dir / "a.srm")
            try:
                with self.assertRaises(VaultPathEscape):
                    sv.restore_snapshot(self.data_dir, self.game, snap_id, skip_safety=True)
            finally:
                sym_b.unlink(missing_ok=True)
                sym_b.write_bytes(b"BETA")

        # Precheck OSError branch
        real_sha = sv.file_sha256
        def fail_on_precheck(path):
            if "save-vault" in str(path):
                raise OSError("read fault")
            return real_sha(path)
        with mock.patch.object(sv, "file_sha256", side_effect=fail_on_precheck):
            res_pre_err = sv.restore_snapshot(self.data_dir, self.game, snap_id, skip_safety=True)
            self.assertTrue(res_pre_err.get("precheck_failed"))

        # run_auto_vault_pass skips game with active save op reservation and breaks on Conflict
        tok, conflict = try_reserve_save_op("g-fault", "finalizing_backup", label="Finishing backup")
        self.assertIsNone(conflict)
        try:
            st = {"games": [self.game], "settings": {"save_management_enabled": True, "save_vault_enabled": True}}
            auto_skip = sv.run_auto_vault_pass(self.data_dir, st)
            self.assertEqual(auto_skip["skipped"], 1)
        finally:
            release_save_op("g-fault", tok)

        with mock.patch.object(sv, "create_snapshot", side_effect=Conflict("cancelled", code="JOB_CANCELLED")):
            st = {"games": [self.game], "settings": {"save_management_enabled": True, "save_vault_enabled": True}}
            auto_cancel = sv.run_auto_vault_pass(self.data_dir, st)
            self.assertEqual(auto_cancel["snapshotted"], 0)
        self.assertGreaterEqual(calls["n"], 0)


if __name__ == "__main__":
    unittest.main()
