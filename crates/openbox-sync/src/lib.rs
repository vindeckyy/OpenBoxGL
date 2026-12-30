//! Saves, Save Vault, Backups (v2), Export, Cloud Sync, Causal Library Sync (v3),
//! Time Machine, Library Health / Repair / Duplicates, and Household sync.

pub mod backup;
pub mod cloud_sync;
pub mod duplicates;
pub mod export;
pub mod household;
pub mod library_health;
pub mod library_sync;
pub mod post_session;
pub mod repair;
pub mod save_tools;
pub mod save_vault;
pub mod saves;
pub mod time_machine;

#[cfg(test)]
mod tests {
    use super::*;
    use openbox_core::default_state;
    use serde_json::json;
    use std::fs;
    use std::io::Write;

    #[test]
    fn auto_backup_keep_honors_setting_with_clamp_and_default() {
        assert_eq!(backup::auto_backup_keep(&json!({})), 4);
        assert_eq!(
            backup::auto_backup_keep(&json!({"backup_auto_keep": 12})),
            12
        );
        assert_eq!(backup::auto_backup_keep(&json!({"backup_auto_keep": 1})), 1);
        assert_eq!(
            backup::auto_backup_keep(&json!({"backup_auto_keep": 52})),
            52
        );
        assert_eq!(backup::auto_backup_keep(&json!({"backup_auto_keep": 0})), 1);
        assert_eq!(
            backup::auto_backup_keep(&json!({"backup_auto_keep": 999})),
            52
        );
        assert_eq!(
            backup::auto_backup_keep(&json!({"backup_auto_keep": "12"})),
            4
        );
    }

    #[test]
    fn scoped_backup_rotation_never_prunes_user_backups() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path();
        let state = default_state();
        let backups = data_dir.join("backups");
        fs::create_dir_all(&backups).unwrap();
        let mut user_backups = Vec::new();
        for index in 1..=5 {
            let path = backups.join(format!(
                "OpenBoxBackup-2026-01-0{index}-00-00-00-000000.zip"
            ));
            fs::write(&path, b"PK\x03\x04user-backup").unwrap();
            user_backups.push(path);
        }

        // Four recovery snapshots, three-deep rotation: only their own family
        // is pruned. `keep=3` in the shared folder used to wipe the user files.
        let mut recovery = Vec::new();
        for _ in 0..4 {
            recovery.push(
                backup::create_backup_scoped(
                    data_dir,
                    &state,
                    Some(&["library".to_owned()]),
                    3,
                    false,
                    2,
                    backup::RECOVERY_BACKUPS,
                )
                .unwrap(),
            );
        }
        for path in &user_backups {
            assert!(
                path.is_file(),
                "{} was pruned by recovery rotation",
                path.display()
            );
        }
        let recovery_dir = data_dir.join(backup::RECOVERY_FOLDER);
        let kept: Vec<_> = fs::read_dir(&recovery_dir)
            .unwrap()
            .flatten()
            .filter(|e| {
                e.file_name()
                    .to_string_lossy()
                    .starts_with(backup::RECOVERY_PREFIX)
            })
            .collect();
        assert!(
            kept.len() <= 3,
            "recovery rotation kept {} archives",
            kept.len()
        );
        assert!(!kept.is_empty());
        assert!(!recovery.is_empty());
    }

    #[test]
    fn backup_v2_roundtrip_v1_read_and_format_retired_410() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path();

        let mut state = default_state();
        state["games"] = json!([
            {"game_id": "g1", "name": "Chrono Trigger", "platform": "SNES", "rating": 5}
        ]);
        state["settings"]["gameyfin_password"] = json!("secret-gf-pass");
        state["settings"]["theme"] = json!("Midnight Circuit");

        // Writing format 1 MUST fail with 410 BACKUP_FORMAT_RETIRED
        let err1 = backup::create_backup(data_dir, &state, None, 0, false, 1).unwrap_err();
        assert_eq!(err1.status, 410);
        assert_eq!(err1.code, "BACKUP_FORMAT_RETIRED");

        // Writing format 99 MUST fail with 400 BACKUP_FORMAT_UNSUPPORTED
        let err99 = backup::create_backup(data_dir, &state, None, 0, false, 99).unwrap_err();
        assert_eq!(err99.status, 400);
        assert_eq!(err99.code, "BACKUP_FORMAT_UNSUPPORTED");

        // Format 2 round-trip
        let archive = backup::create_backup(data_dir, &state, None, 4, false, 2).unwrap();
        assert!(archive.is_file());

        // Diff against modified current state
        let mut modified = state.clone();
        modified["games"][0]["rating"] = json!(4);
        let diff = backup::diff_manifests(&modified, &archive, 50).unwrap();
        assert_eq!(diff["summary"]["changed"], 1);

        // Restore preserves local credentials when archive was redacted
        let dest = tempfile::tempdir().unwrap();
        fs::write(
            dest.path().join("settings.json"),
            serde_json::to_string(&json!({"gameyfin_password": "local-secret"})).unwrap(),
        )
        .unwrap();
        let report = backup::restore_backup(&archive, dest.path(), None, false, true).unwrap();
        assert!(
            report["files"]
                .as_array()
                .unwrap()
                .iter()
                .any(|f| f["verified"] == true)
        );
        let restored_settings: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(dest.path().join("settings.json")).unwrap())
                .unwrap();
        assert_eq!(restored_settings["gameyfin_password"], "local-secret");

        // Format 1 archive (no manifest.format / no files list) MUST still restore cleanly
        let v1_path = dir.path().join("legacy-v1.zip");
        {
            let f = fs::File::create(&v1_path).unwrap();
            let mut zw = zip::ZipWriter::new(f);
            let opts = zip::write::SimpleFileOptions::default();
            zw.start_file("manifest.json", opts).unwrap();
            zw.write_all(br#"{"items":["library"],"created":"2026-01-01T00:00:00"}"#)
                .unwrap();
            zw.start_file("library.json", opts).unwrap();
            zw.write_all(serde_json::to_string(&state).unwrap().as_bytes())
                .unwrap();
            zw.finish().unwrap();
        }
        let v1_dest = tempfile::tempdir().unwrap();
        let v1_rep = backup::restore_backup(&v1_path, v1_dest.path(), None, false, true).unwrap();
        assert_eq!(v1_rep["items"], json!(["library"]));
    }

    #[test]
    fn save_vault_snapshot_diff_and_restore_with_safety_snapshot() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let save_dir = dir.path().join("saves");
        fs::create_dir_all(&save_dir).unwrap();
        let save_file = save_dir.join("slot1.srm");
        fs::write(&save_file, b"original-save-bytes").unwrap();

        let game = json!({
            "game_id": "game-ct",
            "name": "Chrono Trigger",
            "platform": "SNES",
            "save_paths": [save_dir.to_string_lossy()],
        });

        let snap = save_vault::create_snapshot(
            &data_dir,
            &game,
            "manual",
            Some(true),
            None,
            Some(5),
            None,
        )
        .unwrap();
        let snap_id = snap["snapshot_id"].as_str().unwrap().to_owned();
        assert_eq!(snap["files"], 1);

        // Mutate live save
        fs::write(&save_file, b"corrupted-save-bytes").unwrap();
        let diff = save_vault::diff_snapshot(&data_dir, &game, &snap_id).unwrap();
        assert_eq!(diff["counts"]["changed"], 1);

        // Restore must create a pre-restore safety snapshot and restore original bytes
        let res =
            save_vault::restore_snapshot(&data_dir, &game, &snap_id, false, false, false, None)
                .unwrap();
        assert!(res["safety_snapshot_id"].as_str().is_some());
        assert_eq!(res["counts"]["restored"], 1);
        assert_eq!(fs::read(&save_file).unwrap(), b"original-save-bytes");

        // Index now contains original + pre-restore safety snapshot
        let listed = save_vault::list_snapshots(&data_dir, "game-ct");
        assert_eq!(listed.len(), 2);
    }

    #[test]
    fn causal_sync_v3_and_time_machine_end_to_end() {
        let dir = tempfile::tempdir().unwrap();
        let sync_dir = dir.path().join("cloud");
        fs::create_dir_all(&sync_dir).unwrap();

        let mut dev_a = default_state();
        dev_a["games"] = json!([
            {"game_id": "g1", "name": "Chrono Trigger", "platform": "SNES", "genre": "RPG"}
        ]);
        let boot = library_sync::bootstrap_local_catalog(
            &mut dev_a,
            Some("2026-01-01T10:00:00+00:00"),
            Some("dev-a"),
        );
        assert_eq!(boot["changed"], 1);

        // Publish from A to shared folder
        let pub_res =
            library_sync::publish_outbox(&mut dev_a, &sync_dir.to_string_lossy()).unwrap();
        assert_eq!(pub_res["published"], 1);

        // Device B pulls from shared folder
        let mut dev_b = default_state();
        let incoming = library_sync::read_events(&sync_dir.to_string_lossy()).unwrap();
        assert_eq!(incoming.len(), 1);
        let plan = library_sync::preview_sync(&dev_b, &incoming, None).unwrap();
        assert_eq!(plan["counts"]["additions"], 1);
        let applied = library_sync::apply_sync(&mut dev_b, &plan, None, None).unwrap();
        assert_eq!(applied["applied"], 1);
        assert_eq!(dev_b["games"][0]["name"], "Chrono Trigger");

        // Time Machine: edit on A, then plan + apply revert
        let before = dev_a["games"].as_array().unwrap().clone();
        dev_a["games"][0]["genre"] = json!("JRPG");
        let after = dev_a["games"].as_array().unwrap().clone();
        let rec = library_sync::record_local_changes(
            &mut dev_a,
            &before,
            &after,
            Some("2026-01-02T10:00:00+00:00"),
            Some("dev-a"),
        )
        .unwrap();
        let edit_eid = rec["events"][0]["event_id"].as_str().unwrap().to_owned();

        let tl = time_machine::list_events(&dev_a, None, None, Some("g1"), 0, Some(50)).unwrap();
        assert_eq!(tl["total"], 2);

        let rev_plan =
            time_machine::plan_revert(&dev_a, &edit_eid, Some("g1"), None, true).unwrap();
        assert_eq!(rev_plan["noop"], false);
        let rev_res = time_machine::apply_revert(&mut dev_a, &rev_plan).unwrap();
        assert_eq!(rev_res["changed"], true);
        assert_eq!(dev_a["games"][0]["genre"], "RPG");
    }

    #[test]
    fn household_records_challenges_and_leaderboard_opt_in() {
        let dir = tempfile::tempdir().unwrap();
        let sync_dir = dir.path().join("cloud");
        fs::create_dir_all(&sync_dir).unwrap();

        let mut state = default_state();
        state["settings"]["household_stats_sharing"] = json!(true);
        household::record_member(&mut state, "alice", "Alice", "#ff0000", true).unwrap();
        household::record_challenge(
            &mut state,
            "ch1",
            "Beat 2 RPGs",
            Some("alice"),
            "completions",
            2,
            "",
            None,
            None,
            &["alice".to_owned()],
            "open",
        )
        .unwrap();
        household::record_challenge_result(&mut state, "ch1", "alice", 2, true, None, None, None)
            .unwrap();
        household::record_stats_share(
            &mut state,
            "alice",
            "all_time",
            Some(&json!({"completions": 5, "playtime_seconds": 3600})),
            None,
            None,
        )
        .unwrap();

        let recs = household::household_records(&state, false).unwrap();
        let ch_rec = recs.iter().find(|r| r["kind"] == "challenge").unwrap();
        let prog = household::challenge_progress(ch_rec, &recs, Some("alice")).unwrap();
        assert_eq!(prog["completed"], true);
        assert_eq!(prog["winner"]["member_id"], "alice");

        let lb = household::compute_leaderboard(&state, Some("all_time"), 10).unwrap();
        assert_eq!(lb["available"], true);
        assert_eq!(lb["entries"][0]["member_id"], "alice");
        assert_eq!(lb["entries"][0]["rank"], 1);

        // Publish & pull round-trip
        let pub_out =
            household::publish_household_outbox(&mut state, &sync_dir.to_string_lossy()).unwrap();
        assert_eq!(pub_out["published"], 4);
        let mut peer = default_state();
        let pull_out =
            household::pull_household_records(&mut peer, &sync_dir.to_string_lossy()).unwrap();
        assert_eq!(pull_out["applied"], 4);
    }

    #[test]
    fn household_updates_keep_challenges_and_leaderboard() {
        let mut state = default_state();
        state["settings"]["household_stats_sharing"] = json!(true);
        // Every second write keeps its ancestor in the record DAG while the
        // converged views hand out heads only.
        household::record_member(&mut state, "alice", "Alice", "#ff0000", true).unwrap();
        household::record_member(&mut state, "alice", "Alicia", "#ff0000", true).unwrap();
        household::record_challenge(
            &mut state,
            "ch1",
            "Beat 2 RPGs",
            Some("alice"),
            "completions",
            2,
            "",
            None,
            None,
            &["alice".to_owned()],
            "open",
        )
        .unwrap();
        household::record_challenge_result(&mut state, "ch1", "alice", 1, false, None, None, None)
            .unwrap();
        household::record_challenge_result(&mut state, "ch1", "alice", 2, true, None, None, None)
            .unwrap();
        household::record_stats_share(
            &mut state,
            "alice",
            "all_time",
            Some(&json!({"completions": 5})),
            None,
            None,
        )
        .unwrap();

        let history = household::household_record_history(&state).unwrap();
        assert_eq!(history.len(), 6);
        let ch_rec = history.iter().find(|r| r["kind"] == "challenge").unwrap();
        let prog = household::challenge_progress(ch_rec, &history, Some("alice")).unwrap();
        assert_eq!(prog["current"], 2);
        assert_eq!(prog["completed"], true);
        assert_eq!(prog["winner"]["member_id"], "alice");

        // A pruned head slice must stay just as readable.
        let heads = household::household_records(&state, true).unwrap();
        assert_eq!(heads.len(), 4);
        let ch_head = heads.iter().find(|r| r["kind"] == "challenge").unwrap();
        let head_prog = household::challenge_progress(ch_head, &heads, Some("alice")).unwrap();
        assert_eq!(head_prog["current"], 2);
        assert_eq!(head_prog["completed"], true);

        let lb = household::compute_leaderboard(&state, Some("all_time"), 10).unwrap();
        assert_eq!(lb["available"], true);
        assert_eq!(lb["entries"][0]["display_name"], "Alicia");
        assert_eq!(lb["entries"][0]["completions"], 5);

        // Ingestion still requires the complete DAG.
        let orphan = history
            .iter()
            .find(|r| r["kind"] == "challenge_result" && r["payload"]["value"] == json!(2))
            .unwrap();
        assert!(
            household::validate_record_set(std::slice::from_ref(orphan), &[]).is_err(),
            "a pruned ancestor must still be rejected at ingestion"
        );
        assert!(household::latest_records(std::slice::from_ref(orphan)).is_ok());
    }

    #[test]
    fn health_repair_duplicates_and_export() {
        let dir = tempfile::tempdir().unwrap();
        let rom_dir = dir.path().join("roms");
        fs::create_dir_all(&rom_dir).unwrap();
        let rom_path = rom_dir.join("mario.nes");
        fs::write(&rom_path, b"nes").unwrap();

        let mut state = default_state();
        state["games"] = json!([
            {"game_id": "g1", "name": "Super Mario Bros.", "platform": "NES", "path": "/missing/mario.nes", "playtime_seconds": 600},
            {"game_id": "g2", "name": "Super Mario Bros. (USA)", "platform": "NES", "path": "/missing/other.nes", "cover": "/img/c.png"}
        ]);

        let score = library_health::score_library(state["games"].as_array().unwrap(), &state, None);
        assert!(score["score"].as_i64().unwrap() < 100);

        let missing = repair::scan_missing_paths(&state, false, 100, None);
        assert_eq!(missing["count"], 2);
        let cands = repair::scan_candidates(&rom_dir.to_string_lossy(), 100, 4).unwrap();
        let plan = repair::plan_repair(missing["items"].as_array().unwrap(), &cands, None);
        assert_eq!(plan["counts"]["matched"], 1);
        let rep =
            repair::apply_repair(&mut state, plan["matches"].as_array().unwrap(), None).unwrap();
        assert_eq!(rep["updated"], 1);

        let dups = duplicates::find_duplicates(&state, 50, true);
        assert_eq!(dups["count"], 1);
        let merged = duplicates::apply_merge(&mut state, &[0, 1], None).unwrap();
        assert_eq!(merged["merged"], 1);
        assert_eq!(state["games"].as_array().unwrap().len(), 1);
        assert_eq!(state["games"][0]["cover"], "/img/c.png");

        let rows = export::export_rows(state["games"].as_array().unwrap(), false);
        let csv_path = export::write_export(dir.path(), &rows, "csv", false).unwrap();
        assert!(csv_path.is_file());
        assert_eq!(export::list_exports(dir.path()).len(), 1);
    }

    #[test]
    fn cloud_sync_favorite_defaults_to_bool_false() {
        let mut local_game = json!({"game_id": "g1", "name": "Test"});
        let (merged, _) = cloud_sync::merge_game_stats(&mut local_game, &serde_json::Map::new());
        assert_eq!(merged["favorite"], json!(false));
    }

    fn wait_op_terminal(app: &openbox_runtime::AppState, job_id: &str) -> serde_json::Value {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            let op = app.operations.get(job_id).expect("operation exists");
            let st = op["state"].as_str().unwrap_or("");
            if !matches!(st, "queued" | "running" | "cancelling") {
                return op;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "timed out waiting for job {job_id} (state={st})"
            );
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }

    #[test]
    fn vault_launch_id_persists_through_rebuild_and_strict_moment_join() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let save_dir = dir.path().join("saves");
        fs::create_dir_all(&save_dir).unwrap();
        fs::write(save_dir.join("slot1.srm"), b"V1").unwrap();

        let game = json!({
            "game_id": "g-join",
            "name": "JoinTest",
            "platform": "SNES",
            "save_paths": [save_dir.to_string_lossy()],
        });

        // Manual snapshot has NO launch_id
        let manual = save_vault::create_snapshot_with_options(
            &data_dir,
            &game,
            save_vault::CreateSnapshotOptions {
                trigger: "manual",
                include_shared: Some(true),
                keep: Some(10),
                ..Default::default()
            },
        )
        .unwrap();
        assert!(manual.get("launch_id").is_none());

        // Session-close snapshot WITH launch_id
        let close_snap = save_vault::create_snapshot_with_options(
            &data_dir,
            &game,
            save_vault::CreateSnapshotOptions {
                trigger: "session_close",
                include_shared: Some(false),
                keep: Some(10),
                launch_id: Some("run-exact-42"),
                ..Default::default()
            },
        )
        .unwrap();
        let close_id = close_snap["snapshot_id"].as_str().unwrap().to_owned();
        assert_eq!(close_snap["launch_id"], json!("run-exact-42"));

        // Strict join requires BOTH game_id AND launch_id
        assert_eq!(
            save_vault::find_snapshot_for_launch(&data_dir, "g-join", "run-exact-42").unwrap()["id"],
            json!(close_id)
        );
        assert!(
            save_vault::find_snapshot_for_launch(&data_dir, "g-other", "run-exact-42").is_none()
        );
        assert!(save_vault::find_snapshot_for_launch(&data_dir, "g-join", "run-other").is_none());
        assert!(save_vault::find_snapshot_for_launch(&data_dir, "g-join", "").is_none());

        // Corrupt index.json and verify rebuild_index preserves launch_id
        fs::write(
            save_vault::vault_dir_for(&data_dir).join(save_vault::INDEX_FILE_NAME),
            "{corrupt",
        )
        .unwrap();
        let matched =
            save_vault::find_snapshot_for_launch(&data_dir, "g-join", "run-exact-42").unwrap();
        assert_eq!(matched["id"], json!(close_id));
        assert_eq!(matched["launch_id"], json!("run-exact-42"));

        // Deleting/pruning the linked snapshot makes strict join return None (never falls back to manual)
        save_vault::delete_snapshot(&data_dir, Some(&game), &close_id).unwrap();
        assert!(
            save_vault::find_snapshot_for_launch(&data_dir, "g-join", "run-exact-42").is_none()
        );
    }

    #[test]
    fn vault_restore_precheck_corrupt_last_file_changed_root_stale_preview_and_cancel() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let save_dir = dir.path().join("saves");
        let other_dir = dir.path().join("other-saves");
        fs::create_dir_all(&save_dir).unwrap();
        fs::create_dir_all(&other_dir).unwrap();
        let f1 = save_dir.join("a_first.srm");
        let f2 = save_dir.join("z_last.srm");
        fs::write(&f1, b"SNAP-FIRST").unwrap();
        fs::write(&f2, b"SNAP-LAST").unwrap();

        let game = json!({
            "game_id": "g-restore",
            "name": "RestoreTest",
            "platform": "SNES",
            "save_paths": [save_dir.to_string_lossy()],
        });

        // Cancellation before commit leaves zero snapshots and zero staging leftovers
        let cancel_now = std::sync::atomic::AtomicBool::new(true);
        let cancel_err = save_vault::create_snapshot_with_options(
            &data_dir,
            &game,
            save_vault::CreateSnapshotOptions {
                trigger: "session_close",
                include_shared: Some(false),
                cancel_flag: Some(&cancel_now),
                ..Default::default()
            },
        )
        .unwrap_err();
        assert_eq!(cancel_err.code, "JOB_CANCELLED");
        assert!(save_vault::list_snapshots(&data_dir, "g-restore").is_empty());

        let snap = save_vault::create_snapshot(
            &data_dir,
            &game,
            "manual",
            Some(true),
            None,
            Some(5),
            None,
        )
        .unwrap();
        let snap_id = snap["snapshot_id"].as_str().unwrap().to_owned();

        // Changed root must fail diff & restore with VAULT_PATH_ESCAPE
        let moved_game = json!({
            "game_id": "g-restore",
            "name": "RestoreTest",
            "platform": "SNES",
            "save_paths": [other_dir.to_string_lossy()],
        });
        let root_err = save_vault::diff_snapshot(&data_dir, &moved_game, &snap_id).unwrap_err();
        assert_eq!(root_err.code, "VAULT_PATH_ESCAPE");

        // Stale preview_digest must abort with PREVIEW_STALE before creating safety snapshot
        fs::write(&f1, b"LIVE-V2").unwrap();
        let dry = save_vault::restore_snapshot_with_options(
            &data_dir,
            &game,
            &snap_id,
            save_vault::RestoreSnapshotOptions {
                dry_run: true,
                ..Default::default()
            },
        )
        .unwrap();
        let digest_v2 = dry["preview_digest"].as_str().unwrap().to_owned();
        assert!(!digest_v2.is_empty());

        fs::write(&f1, b"LIVE-V3-CHANGED-AFTER-PREVIEW").unwrap();
        let stale_err = save_vault::restore_snapshot_with_options(
            &data_dir,
            &game,
            &snap_id,
            save_vault::RestoreSnapshotOptions {
                dry_run: false,
                expected_preview_digest: Some(&digest_v2),
                ..Default::default()
            },
        )
        .unwrap_err();
        assert_eq!(stale_err.code, "PREVIEW_STALE");
        assert_eq!(fs::read(&f1).unwrap(), b"LIVE-V3-CHANGED-AFTER-PREVIEW");
        assert_eq!(save_vault::list_snapshots(&data_dir, "g-restore").len(), 1);

        // Corrupt the LAST archived file: precheck must abort BEFORE touching f1!
        let idx = save_vault::load_index(&data_dir);
        let entry = &idx["snapshots"][0];
        let snap_dir = save_vault::vault_dir_for(&data_dir)
            .join(entry["game_key"].as_str().unwrap())
            .join(entry["folder"].as_str().unwrap());
        let manifest: serde_json::Value = serde_json::from_str(
            &fs::read_to_string(snap_dir.join(save_vault::SNAPSHOT_FILE_NAME)).unwrap(),
        )
        .unwrap();
        let last_file = manifest["files"]
            .as_array()
            .unwrap()
            .iter()
            .find(|m| m["relpath"] == "z_last.srm")
            .unwrap();
        fs::write(
            snap_dir.join(last_file["archive_rel"].as_str().unwrap()),
            b"TAMPERED-CORRUPT-BYTES",
        )
        .unwrap();

        fs::write(&f1, b"LIVE-UNTOUCHED-1").unwrap();
        fs::write(&f2, b"LIVE-UNTOUCHED-2").unwrap();
        let precheck_res =
            save_vault::restore_snapshot(&data_dir, &game, &snap_id, false, false, false, None)
                .unwrap();
        assert_eq!(precheck_res["precheck_failed"], json!(true));
        assert_eq!(precheck_res["counts"]["restored"], json!(0));
        assert_eq!(precheck_res["counts"]["error"], json!(1));
        assert!(precheck_res["safety_snapshot_id"].is_null());
        assert_eq!(fs::read(&f1).unwrap(), b"LIVE-UNTOUCHED-1");
        assert_eq!(fs::read(&f2).unwrap(), b"LIVE-UNTOUCHED-2");
    }

    #[cfg(unix)]
    #[test]
    fn vault_restore_partial_io_error_retains_safety_snapshot_and_reports_failed_files() {
        use std::os::unix::fs::PermissionsExt;

        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let save_dir = dir.path().join("saves");
        let sub_ro = save_dir.join("locked");
        fs::create_dir_all(&sub_ro).unwrap();
        let f_ok = save_dir.join("a_ok.srm");
        let f_fail = sub_ro.join("b_fail.srm");
        fs::write(&f_ok, b"ORIG-OK").unwrap();
        fs::write(&f_fail, b"ORIG-FAIL").unwrap();

        let game = json!({
            "game_id": "g-ioerr",
            "name": "IoErrGame",
            "platform": "PC",
            "save_paths": [save_dir.to_string_lossy()],
        });

        let snap = save_vault::create_snapshot(
            &data_dir,
            &game,
            "manual",
            Some(true),
            None,
            Some(5),
            None,
        )
        .unwrap();
        let snap_id = snap["snapshot_id"].as_str().unwrap().to_owned();

        fs::write(&f_ok, b"LIVE-OK-NEW").unwrap();
        fs::write(&f_fail, b"LIVE-FAIL-NEW").unwrap();
        // Make subdirectory read-only so creating temp file / rename fails for b_fail.srm
        fs::set_permissions(&sub_ro, fs::Permissions::from_mode(0o555)).unwrap();

        let res =
            save_vault::restore_snapshot(&data_dir, &game, &snap_id, false, false, false, None)
                .unwrap();

        // Restore write permission immediately so tempdir cleanup succeeds
        fs::set_permissions(&sub_ro, fs::Permissions::from_mode(0o755)).unwrap();

        // Only verify partial failure if running as non-root (root bypasses 0555)
        if res["counts"]["error"].as_u64().unwrap_or(0) > 0 {
            let safety_id = res["safety_snapshot_id"]
                .as_str()
                .expect("safety snapshot retained on partial write failure");
            assert_eq!(res["partial_failure"], json!(true));
            assert_eq!(res["counts"]["restored"], json!(1));
            assert_eq!(res["counts"]["error"], json!(1));
            assert_eq!(
                res["failure_sample"][0]["relpath"],
                json!("locked/b_fail.srm")
            );
            assert_eq!(fs::read(&f_ok).unwrap(), b"ORIG-OK");
            assert_eq!(fs::read(&f_fail).unwrap(), b"LIVE-FAIL-NEW");

            // Recover original live bytes using the retained safety snapshot!
            let rec =
                save_vault::restore_snapshot(&data_dir, &game, safety_id, false, true, false, None)
                    .unwrap();
            assert_eq!(rec["counts"]["error"], json!(0));
            assert_eq!(fs::read(&f_ok).unwrap(), b"LIVE-OK-NEW");
            assert_eq!(fs::read(&f_fail).unwrap(), b"LIVE-FAIL-NEW");
        }
    }

    #[test]
    fn post_session_coordinator_honors_toggles_opt_out_shared_exclusion_and_recap_pairing() {
        let dir = tempfile::tempdir().unwrap();
        let data_dir = dir.path().join("data");
        let save_dir = dir.path().join("saves");
        let shared_file = dir.path().join("shared/memcard.ps2");
        fs::create_dir_all(&save_dir).unwrap();
        fs::create_dir_all(shared_file.parent().unwrap()).unwrap();
        fs::write(save_dir.join("slot1.sav"), b"SAVE-BYTES-V1").unwrap();
        fs::write(&shared_file, b"SHARED-MEMCARD").unwrap();

        let app = openbox_runtime::AppState::new(
            Some(data_dir.clone()),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        let mut state = default_state();
        state["games"] = json!([
            {
                "game_id": "g-pc",
                "name": "Hades",
                "platform": "PC",
                "save_paths": [save_dir.to_string_lossy(), shared_file.to_string_lossy()],
                "save_sources": {
                    shared_file.to_string_lossy().to_string(): {"shared": true}
                }
            },
            {
                "game_id": "g-empty",
                "name": "EmptyGame",
                "platform": "PC",
                "save_paths": []
            }
        ]);

        // 1. save_management_enabled=false -> neither ZIP nor Vault runs
        state["settings"]["save_management_enabled"] = json!(false);
        state["settings"]["backup_on_close"] = json!(true);
        state["settings"]["save_vault_enabled"] = json!(true);
        state["settings"]["save_vault_on_close"] = json!(true);
        app.store.save(&state).unwrap();
        let off = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-pc".into(),
                launch_id: "lid-off".into(),
                reliable_exit: true,
                unreliable_reason: String::new(),
                expected_save_paths_fingerprint: None,
            },
        );
        assert_eq!(off.vault["status"], json!("off"));
        assert_eq!(off.zip_backup["status"], json!("off"));
        assert!(off.vault_job_id.is_none());
        assert!(off.zip_job_id.is_none());

        // 2. Unreliable/ambiguous exit -> skipped, never queued
        state["settings"]["save_management_enabled"] = json!(true);
        app.store.save(&state).unwrap();
        let skipped = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-pc".into(),
                launch_id: "lid-ambig".into(),
                reliable_exit: false,
                unreliable_reason: "Game process was not observed.".into(),
                expected_save_paths_fingerprint: None,
            },
        );
        assert_eq!(skipped.vault["status"], json!("skipped"));
        assert_eq!(skipped.zip_backup["status"], json!("skipped"));
        assert!(skipped.vault_job_id.is_none());
        assert!(skipped.zip_job_id.is_none());

        // 3. Changed save mapping -> skipped
        let changed = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-pc".into(),
                launch_id: "lid-moved".into(),
                reliable_exit: true,
                unreliable_reason: String::new(),
                expected_save_paths_fingerprint: Some("stale-fingerprint".into()),
            },
        );
        assert_eq!(changed.vault["status"], json!("skipped"));
        assert_eq!(changed.zip_backup["status"], json!("skipped"));

        // 4. Both toggles on -> both run once, shared root excluded from Vault, launch_id stored,
        //    and cached recap updated ONLY for matching launch_id!
        app.sse.store_session_recap(json!({
            "launch_id": "lid-both",
            "game_id": "g-pc",
            "name": "Hades",
        }));
        let both = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-pc".into(),
                launch_id: "lid-both".into(),
                reliable_exit: true,
                unreliable_reason: String::new(),
                expected_save_paths_fingerprint: Some(post_session::save_paths_fingerprint(
                    &state["games"][0],
                )),
            },
        );
        assert_eq!(both.vault["status"], json!("running"));
        assert_eq!(both.zip_backup["status"], json!("running"));
        let v_jid = both.vault_job_id.as_deref().unwrap();
        let z_jid = both.zip_job_id.as_deref().unwrap();
        let v_op = wait_op_terminal(&app, v_jid);
        let z_op = wait_op_terminal(&app, z_jid);
        assert_eq!(v_op["state"], json!("done"));
        assert_eq!(z_op["state"], json!("done"));
        // Shared root excluded on session_close -> only 1 file snapshotted in Vault!
        assert_eq!(v_op["result"]["files"], json!(1));
        assert_eq!(v_op["result"]["launch_id"], json!("lid-both"));
        assert!(
            z_op["result"]["backup"]
                .as_str()
                .unwrap()
                .ends_with("-on-close.zip")
        );
        // Reservation automatically released
        assert!(app.registry.active_save_op("g-pc").is_none());
        // Cached recap updated with exact snapshot_id and backup name
        let cached_recap = app.sse.last_session_recap().unwrap();
        assert_eq!(cached_recap["vault"]["status"], json!("saved"));
        assert_eq!(
            cached_recap["vault"]["snapshot_id"],
            v_op["result"]["snapshot_id"]
        );
        assert_eq!(cached_recap["zip_backup"]["status"], json!("saved"));
        assert_eq!(
            cached_recap["zip_backup"]["backup"],
            z_op["result"]["backup"]
        );

        // 5. History off -> Vault still runs, but omits launch_id from manifest & index!
        state["settings"]["track_session_history"] = json!(false);
        state["settings"]["backup_on_close"] = json!(false);
        app.store.save(&state).unwrap();
        let hist_off = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-pc".into(),
                launch_id: "lid-private".into(),
                reliable_exit: true,
                unreliable_reason: String::new(),
                expected_save_paths_fingerprint: None,
            },
        );
        assert_eq!(hist_off.zip_backup["status"], json!("off"));
        let priv_op = wait_op_terminal(&app, hist_off.vault_job_id.as_deref().unwrap());
        assert_eq!(priv_op["state"], json!("done"));
        assert!(priv_op["result"].get("launch_id").is_none());
        assert!(save_vault::find_snapshot_for_launch(&data_dir, "g-pc", "lid-private").is_none());

        // 6. Game with no saves -> clean no_saves, not error
        state["settings"]["backup_on_close"] = json!(true);
        app.store.save(&state).unwrap();
        let empty_res = post_session::coordinate_post_session_saves(
            &app,
            post_session::PostSessionSaveInput {
                game_id: "g-empty".into(),
                launch_id: "lid-empty".into(),
                reliable_exit: true,
                unreliable_reason: String::new(),
                expected_save_paths_fingerprint: None,
            },
        );
        assert_eq!(empty_res.zip_backup["status"], json!("no_saves"));
        let ev_op = wait_op_terminal(&app, empty_res.vault_job_id.as_deref().unwrap());
        assert_eq!(ev_op["state"], json!("done"));
        assert_eq!(ev_op["result"]["no_saves"], json!(true));

        // 7. Scheduled auto vault pass skips game with active save reservation
        let active_guard = app
            .registry
            .try_reserve_save_op("g-pc", "restoring_saves", "", "Restoring saves", true, None)
            .unwrap();
        let pass = save_vault::run_auto_vault_pass_with_registry(
            &data_dir,
            &state,
            None,
            Some(&app.registry),
        );
        assert_eq!(pass["snapshotted"], json!(0));
        assert_eq!(pass["skipped"], json!(2));
        drop(active_guard);

        // 8. Fast-job-before-recap-publish race: patching before publish_session_recap_once
        //    is atomically drained into the stored & broadcast recap.
        app.sse.clear_session_recap();
        app.sse.patch_session_recap_field(
            "lid-race",
            "vault",
            json!({"status": "saved", "snapshot_id": "snap-early", "from_this_launch": true}),
        );
        assert!(app.sse.publish_session_recap_once(json!({
            "launch_id": "lid-race",
            "game_id": "g-pc",
            "vault": {"status": "running", "job_id": "j-early"},
        })));
        let merged = app.sse.last_session_recap().unwrap();
        assert_eq!(merged["vault"]["status"], json!("saved"));
        assert_eq!(merged["vault"]["snapshot_id"], json!("snap-early"));

        // 9. Registered AppState::set_post_session_hook fires cleanly with SessionExitOutcome
        //    and detects mid-session save_paths changes via PostSessionEvent::save_paths_fingerprint.
        app.set_post_session_hook(std::sync::Arc::new(|hook_app, ev| {
            let res = post_session::coordinate_post_session_saves(
                hook_app,
                post_session::PostSessionSaveInput {
                    game_id: ev.game_id.clone(),
                    launch_id: ev.launch_id.clone(),
                    reliable_exit: ev.outcome.is_confirmed_exit(),
                    unreliable_reason: ev.outcome.reason.clone().unwrap_or_default(),
                    expected_save_paths_fingerprint: ev.save_paths_fingerprint.clone(),
                },
            );
            Some(res.to_recap_patch())
        }));
        let patch_unrel = app
            .invoke_post_session_hook(&openbox_runtime::PostSessionEvent {
                game_id: "g-pc".to_owned(),
                launch_id: "lid-hook-unrel".to_owned(),
                game_name: "PC RPG".to_owned(),
                platform: "PC".to_owned(),
                started_at: "2026-01-01T00:00:00Z".to_owned(),
                stopped_at: "2026-01-01T00:01:00Z".to_owned(),
                seconds: 60,
                outcome: openbox_runtime::SessionExitOutcome::timed_out("Bounded timeout"),
                history_enabled: true,
                recap_enabled: true,
                save_paths_fingerprint: Some(openbox_runtime::save_paths_fingerprint(
                    &state["games"][0],
                )),
            })
            .unwrap();
        assert_eq!(patch_unrel["vault"]["status"], json!("skipped"));
        assert_eq!(patch_unrel["zip_backup"]["status"], json!("skipped"));

        // Mid-session save_paths edit passed via PostSessionEvent::save_paths_fingerprint skips
        // automatic close-time copies even on a clean exit.
        let mut edited_game = state["games"][0].clone();
        edited_game["save_paths"] = json!([dir.path().join("different_saves").to_string_lossy()]);
        let stale_launch_fp = openbox_runtime::save_paths_fingerprint(&edited_game);
        let patch_changed = app
            .invoke_post_session_hook(&openbox_runtime::PostSessionEvent {
                game_id: "g-pc".to_owned(),
                launch_id: "lid-hook-changed".to_owned(),
                game_name: "PC RPG".to_owned(),
                platform: "PC".to_owned(),
                started_at: "2026-01-01T00:00:00Z".to_owned(),
                stopped_at: "2026-01-01T00:01:00Z".to_owned(),
                seconds: 60,
                outcome: openbox_runtime::SessionExitOutcome::clean(),
                history_enabled: true,
                recap_enabled: true,
                save_paths_fingerprint: Some(stale_launch_fp),
            })
            .unwrap();
        assert_eq!(patch_changed["vault"]["status"], json!("skipped"));
        assert_eq!(patch_changed["zip_backup"]["status"], json!("skipped"));
        assert!(
            patch_changed["vault"]["reason"]
                .as_str()
                .unwrap_or("")
                .contains("save paths changed")
        );
    }

    #[test]
    fn cloud_sync_merge_keeps_canonical_progress_values() {
        use serde_json::Map;
        // "Mastered" is a canonical OpenBox progress value; a remote record
        // that only knows legacy cloud values must not overwrite it.
        let mut game = json!({"game_id": "g1", "progress": "Mastered"});
        let mut saved = Map::new();
        saved.insert("progress".into(), json!("Playing"));
        cloud_sync::merge_game_stats(&mut game, &saved);
        assert_eq!(game["progress"], json!("Mastered"));

        // A canonical remote value still syncs into a blank local slot.
        let mut game = json!({"game_id": "g2", "progress": ""});
        let mut saved = Map::new();
        saved.insert("progress".into(), json!("Mastered"));
        cloud_sync::merge_game_stats(&mut game, &saved);
        assert_eq!(game["progress"], json!("Mastered"));

        // Non-canonical remote values are ignored, never written through.
        let mut game = json!({"game_id": "g3", "progress": "Paused"});
        let mut saved = Map::new();
        saved.insert("progress".into(), json!("Dropped"));
        cloud_sync::merge_game_stats(&mut game, &saved);
        assert_eq!(game["progress"], json!("Paused"));
    }

    #[test]
    fn household_all_time_stats_ignore_unplayed_backlog() {
        let state = json!({
            "games": [
                {"game_id": "g1", "play_count": 3, "playtime_seconds": 120},
                {"game_id": "g2", "play_count": 0, "playtime_seconds": 0},
                {"game_id": "g3"},
                {"game_id": "g4"},
            ],
            "history": [
                {"game_id": "g1", "seconds": 60, "started_at": "2026-01-01T00:00:00Z"},
            ],
        });
        let stats = household::collect_stats(&state, "all_time", None).unwrap();
        assert_eq!(stats["games_played"], json!(1));
        assert_eq!(stats["playtime_seconds"], json!(120));
        assert_eq!(stats["sessions"], json!(1));
    }

    #[test]
    fn household_open_challenge_accepts_every_member() {
        let mut state = default_state();
        household::record_member(&mut state, "alice", "Alice", "#ff0000", true).unwrap();
        household::record_challenge(
            &mut state,
            "ch1",
            "Open challenge",
            Some("alice"),
            "completions",
            1,
            "",
            None,
            None,
            &[],
            "open",
        )
        .unwrap();
        household::record_challenge_result(&mut state, "ch1", "alice", 1, true, None, None, None)
            .unwrap();
        let recs = household::household_records(&state, false).unwrap();
        // `record_challenge` omits the key for open challenges; peers may sync
        // an explicit empty list, which must stay open to every member.
        let open = json!({
            "challenge_id": "ch1",
            "title": "Open challenge",
            "metric": "completions",
            "target": 1,
            "created_by": "alice",
            "status": "open",
            "participant_ids": [],
        });
        let prog = household::challenge_progress(&open, &recs, Some("alice")).unwrap();
        assert_eq!(prog["current"], json!(1));
        assert_eq!(prog["completed"], json!(true));
        assert_eq!(prog["winner"]["member_id"], json!("alice"));

        // A non-empty list still restricts results.
        let restricted = json!({
            "challenge_id": "ch1",
            "title": "Open challenge",
            "metric": "completions",
            "target": 1,
            "created_by": "alice",
            "status": "open",
            "participant_ids": ["bob"],
        });
        let prog = household::challenge_progress(&restricted, &recs, Some("alice")).unwrap();
        assert_eq!(prog["current"], json!(0));
        assert_eq!(prog["completed"], json!(false));
    }
}
