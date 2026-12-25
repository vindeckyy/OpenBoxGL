//! Post-session save-protection coordinator (Work Package C1 & C2).
//!
//! Invoked via the CLI bootstrap post-session callback on `AppState` so `openbox-emulators`
//! never acquires a reverse dependency on `openbox-sync`.
//!
//! Guarantees:
//! - Takes immutable `(game_id, launch_id, reliable_exit, ...)`, re-resolves the game by stable
//!   ID, and never holds a 50k-game state snapshot inside a queued job.
//! - Honors `save_management_enabled`, `backup_on_close`, `save_vault_enabled`, and
//!   `save_vault_on_close` strictly and independently (both defaults remain `false`).
//! - Uses a short-lived per-game finalization reservation on `ProcessRegistry` (never a global
//!   process lock) released automatically via `Arc<SaveReservationGuard>` on completion,
//!   cancellation, failure, rejection, or shutdown.
//! - Carries server-issued `launch_id` into close-triggered Vault manifest & index ONLY when
//!   `track_session_history` is enabled.
//! - Updates cached `session.recap` strictly for the matching `launch_id` when async jobs finish.

use std::sync::Arc;

use jiff::Timestamp;
use openbox_runtime::{AppState, SaveOperationConflict};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::save_vault::{
    CreateSnapshotOptions, DEFAULT_KEEP, clamp_keep, create_snapshot_with_options,
};
use crate::saves::{SaveError, backup_saves_cancellable, enforce_backup_limit};

#[derive(Debug, Clone)]
pub struct PostSessionSaveInput {
    pub game_id: String,
    pub launch_id: String,
    pub reliable_exit: bool,
    pub unreliable_reason: String,
    /// Optional save-paths fingerprint captured at launch time. When provided and different
    /// from the game's current `save_paths`, automatic close-time copies are skipped.
    pub expected_save_paths_fingerprint: Option<String>,
}

#[derive(Debug, Clone)]
pub struct PostSessionSaveResult {
    pub vault: Value,
    pub zip_backup: Value,
    pub vault_job_id: Option<String>,
    pub zip_job_id: Option<String>,
}

impl PostSessionSaveResult {
    /// Mergeable additive JSON object (`{"vault": ..., "zip_backup": ...}`) for `session.recap`.
    pub fn to_recap_patch(&self) -> Value {
        json!({
            "vault": self.vault,
            "zip_backup": self.zip_backup,
        })
    }
}

/// Deterministic SHA-256 fingerprint of a game's configured `save_paths`.
/// Used to detect changed save mappings between launch/enqueue and worker execution.
pub fn save_paths_fingerprint(game: &Value) -> String {
    let mut paths: Vec<String> = game
        .get("save_paths")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    paths.sort();
    paths.dedup();
    let mut hasher = Sha256::new();
    for p in paths {
        hasher.update(p.as_bytes());
        hasher.update(b"\0");
    }
    hex::encode(hasher.finalize())
}

fn has_explicit_save_paths(game: &Value) -> bool {
    game.get("save_paths")
        .and_then(Value::as_array)
        .is_some_and(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .any(|s| !s.trim().is_empty())
        })
}

fn resolve_game_by_id(app: &AppState, game_id: &str) -> Option<(Value, Value)> {
    let state = app.load_state_view().ok()?;
    let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
    let game = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|arr| {
            arr.iter()
                .find(|g| g.get("game_id").and_then(Value::as_str) == Some(game_id))
        })
        .cloned()?;
    // `state` Arc is dropped here so no 50k-game snapshot is ever retained.
    Some((game, settings))
}

fn load_settings_only(app: &AppState) -> Value {
    app.load_state_view()
        .ok()
        .and_then(|s| s.get("settings").cloned())
        .unwrap_or_else(|| json!({}))
}

#[allow(clippy::too_many_arguments)]
pub fn build_vault_outcome(
    status: &str,
    job_id: Option<&str>,
    snapshot_id: Option<&str>,
    reason: &str,
    captured_at: Option<&str>,
    from_this_launch: bool,
) -> Value {
    json!({
        "status": status,
        "job_id": job_id,
        "snapshot_id": snapshot_id,
        "reason": reason,
        "captured_at": captured_at,
        "from_this_launch": from_this_launch,
    })
}

#[allow(clippy::too_many_arguments)]
pub fn build_zip_outcome(
    status: &str,
    job_id: Option<&str>,
    backup: Option<&str>,
    reason: &str,
    captured_at: Option<&str>,
    from_this_launch: bool,
) -> Value {
    json!({
        "status": status,
        "job_id": job_id,
        "snapshot_id": Value::Null,
        "backup": backup,
        "reason": reason,
        "captured_at": captured_at,
        "from_this_launch": from_this_launch,
    })
}

pub fn build_checkpoint_outcome(
    status: &str,
    capture_id: Option<&str>,
    reason: &str,
    captured_at: Option<&str>,
    from_this_launch: bool,
) -> Value {
    json!({
        "status": status,
        "job_id": Value::Null,
        "snapshot_id": capture_id,
        "capture_id": capture_id,
        "reason": reason,
        "captured_at": captured_at,
        "from_this_launch": from_this_launch,
    })
}

pub fn build_unknown_save_outcomes() -> Value {
    json!({
        "checkpoint": build_checkpoint_outcome("unknown", None, "", None, false),
        "vault": build_vault_outcome("unknown", None, None, "", None, false),
        "zip_backup": build_zip_outcome("unknown", None, None, "", None, false),
    })
}

fn is_permission_error_text(msg: &str) -> bool {
    let lower = msg.to_ascii_lowercase();
    lower.contains("permission denied")
        || lower.contains("access is denied")
        || lower.contains("operation not permitted")
        || lower.contains("eacces")
        || lower.contains("eperm")
}

fn update_recap_field(app: &AppState, launch_id: &str, key: &str, outcome: Value) {
    app.sse.patch_session_recap_field(launch_id, key, outcome);
}

/// Run the post-session save-protection coordinator after a session finishes.
/// Queues configured ZIP backup and/or Save Vault snapshot via `AppState.jobs` (never HTTP
/// calls to self), holds a per-game finalization reservation until completion/cancellation,
/// and returns initial truthful recap outcomes immediately.
pub fn coordinate_post_session_saves(
    app: &Arc<AppState>,
    input: PostSessionSaveInput,
) -> PostSessionSaveResult {
    let game_id = input.game_id.trim().to_owned();
    let launch_id = input.launch_id.trim().to_owned();
    let settings = load_settings_only(app);

    let save_mgmt_enabled = settings
        .get("save_management_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    if !save_mgmt_enabled {
        return PostSessionSaveResult {
            vault: build_vault_outcome(
                "off",
                None,
                None,
                "Save management is turned off.",
                None,
                false,
            ),
            zip_backup: build_zip_outcome(
                "off",
                None,
                None,
                "Save management is turned off.",
                None,
                false,
            ),
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    let backup_on_close = settings
        .get("backup_on_close")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let save_vault_enabled = settings
        .get("save_vault_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let save_vault_on_close = settings
        .get("save_vault_on_close")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let want_vault = save_vault_enabled && save_vault_on_close;
    let want_zip = backup_on_close;

    if !want_vault && !want_zip {
        return PostSessionSaveResult {
            vault: build_vault_outcome("off", None, None, "", None, false),
            zip_backup: build_zip_outcome("off", None, None, "", None, false),
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    fn skip_or_off(enabled: bool, reason: &str) -> (&'static str, &str) {
        if enabled {
            ("skipped", reason)
        } else {
            ("off", "")
        }
    }

    if !input.reliable_exit {
        let reason = if input.unreliable_reason.trim().is_empty() {
            "Session end could not be reliably confirmed; automatic backup skipped. You can take a manual snapshot once safe."
        } else {
            input.unreliable_reason.trim()
        };
        let (vs, vr) = skip_or_off(want_vault, reason);
        let (zs, zr) = skip_or_off(want_zip, reason);
        return PostSessionSaveResult {
            vault: build_vault_outcome(vs, None, None, vr, None, false),
            zip_backup: build_zip_outcome(zs, None, None, zr, None, false),
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    if game_id.is_empty() {
        let reason = "Game identity is missing; automatic backup skipped.";
        let (vs, vr) = skip_or_off(want_vault, reason);
        let (zs, zr) = skip_or_off(want_zip, reason);
        return PostSessionSaveResult {
            vault: build_vault_outcome(vs, None, None, vr, None, false),
            zip_backup: build_zip_outcome(zs, None, None, zr, None, false),
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    let Some((game, fresh_settings)) = resolve_game_by_id(app, &game_id) else {
        let reason = "Game was removed from the library; automatic backup skipped.";
        let (vs, vr) = skip_or_off(want_vault, reason);
        let (zs, zr) = skip_or_off(want_zip, reason);
        return PostSessionSaveResult {
            vault: build_vault_outcome(vs, None, None, vr, None, false),
            zip_backup: build_zip_outcome(zs, None, None, zr, None, false),
            vault_job_id: None,
            zip_job_id: None,
        };
    };

    let enqueue_fp = save_paths_fingerprint(&game);
    if let Some(ref expected_fp) = input.expected_save_paths_fingerprint
        && !expected_fp.is_empty()
        && *expected_fp != enqueue_fp
    {
        let reason = "Game save paths changed during the session; automatic backup skipped.";
        let (vs, vr) = skip_or_off(want_vault, reason);
        let (zs, zr) = skip_or_off(want_zip, reason);
        return PostSessionSaveResult {
            vault: build_vault_outcome(vs, None, None, vr, None, false),
            zip_backup: build_zip_outcome(zs, None, None, zr, None, false),
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    let mut zip_outcome = if !want_zip {
        build_zip_outcome("off", None, None, "", None, false)
    } else if !has_explicit_save_paths(&game) {
        build_zip_outcome(
            "no_saves",
            None,
            None,
            "No explicit save paths configured for this game.",
            None,
            true,
        )
    } else {
        Value::Null
    };
    let run_zip = want_zip && zip_outcome.is_null();
    let run_vault = want_vault;

    if !run_vault && !run_zip {
        return PostSessionSaveResult {
            vault: build_vault_outcome("off", None, None, "", None, false),
            zip_backup: zip_outcome,
            vault_job_id: None,
            zip_job_id: None,
        };
    }

    // Per-game finalization reservation (NOT global): other games can launch freely.
    let reservation = match app.registry.try_reserve_save_op(
        &game_id,
        "finalizing_backup",
        &launch_id,
        "Finishing backup",
        true,
        (!launch_id.is_empty()).then_some(launch_id.as_str()),
    ) {
        Ok(guard) => Arc::new(guard),
        Err(conflict) => {
            let reason = match conflict {
                SaveOperationConflict::GameRunning { .. } => {
                    "Skipped because another session of this game is already running. Take a manual snapshot once safe."
                }
                SaveOperationConflict::ActiveSaveOp(_) => {
                    "Skipped because another save backup or restore is already in progress for this game."
                }
            };
            let vault_out = if run_vault {
                build_vault_outcome("skipped", None, None, reason, None, false)
            } else {
                build_vault_outcome("off", None, None, "", None, false)
            };
            let zip_out = if run_zip {
                build_zip_outcome("skipped", None, None, reason, None, false)
            } else {
                zip_outcome
            };
            return PostSessionSaveResult {
                vault: vault_out,
                zip_backup: zip_out,
                vault_job_id: None,
                zip_job_id: None,
            };
        }
    };

    let history_enabled = fresh_settings
        .get("track_session_history")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let vault_keep = clamp_keep(
        fresh_settings
            .get("save_vault_keep")
            .and_then(Value::as_i64),
        DEFAULT_KEEP,
    );
    let backup_limit = fresh_settings
        .get("save_backup_limit")
        .and_then(Value::as_u64)
        .unwrap_or(10) as usize;

    let mut vault_job_id: Option<String> = None;
    let vault_outcome = if run_vault {
        let mut input_meta = Map::new();
        input_meta.insert("game_id".into(), Value::String(game_id.clone()));
        input_meta.insert("trigger".into(), Value::String("session_close".to_owned()));
        if history_enabled && !launch_id.is_empty() {
            input_meta.insert("launch_id".into(), Value::String(launch_id.clone()));
        }
        let job_name = format!("save-vault-snapshot:{game_id}");
        let app_v = Arc::clone(app);
        let gid_v = game_id.clone();
        let lid_v = launch_id.clone();
        let fp_v = enqueue_fp.clone();
        let res_v = Arc::clone(&reservation);
        match app.jobs.submit(
            &job_name,
            false,
            Some("saves.backup"),
            Some(&Value::Object(input_meta)),
            move |jctx| {
                let _hold_guard = res_v;
                let jid = jctx.job_id.clone();
                if jctx.is_cancelled() {
                    update_recap_field(
                        &app_v,
                        &lid_v,
                        "vault",
                        build_vault_outcome(
                            "cancelled",
                            Some(&jid),
                            None,
                            "Save Vault snapshot was cancelled.",
                            None,
                            true,
                        ),
                    );
                    return Err("Save Vault snapshot was cancelled.".to_owned());
                }
                let Some((live_game, live_settings)) = resolve_game_by_id(&app_v, &gid_v) else {
                    let reason = "Game was removed before Save Vault snapshot ran.";
                    update_recap_field(
                        &app_v,
                        &lid_v,
                        "vault",
                        build_vault_outcome("skipped", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_v,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                };
                let still_enabled = live_settings
                    .get("save_management_enabled")
                    .and_then(Value::as_bool)
                    .unwrap_or(true)
                    && live_settings
                        .get("save_vault_enabled")
                        .and_then(Value::as_bool)
                        .unwrap_or(true)
                    && live_settings
                        .get("save_vault_on_close")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                if !still_enabled {
                    let reason = "Save Vault on close was disabled before snapshot started.";
                    update_recap_field(
                        &app_v,
                        &lid_v,
                        "vault",
                        build_vault_outcome("off", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_v,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                }
                if save_paths_fingerprint(&live_game) != fp_v {
                    let reason = "Game save paths changed before Save Vault snapshot started.";
                    update_recap_field(
                        &app_v,
                        &lid_v,
                        "vault",
                        build_vault_outcome("skipped", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_v,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                }
                let live_history = live_settings
                    .get("track_session_history")
                    .and_then(Value::as_bool)
                    .unwrap_or(true)
                    && history_enabled;
                let mut cb = |cur: usize, total: usize| {
                    jctx.progress(json!({
                        "current": cur,
                        "total": total,
                        "message": "Backing up saves to Vault",
                    }));
                };
                match create_snapshot_with_options(
                    &app_v.data_dir,
                    &live_game,
                    CreateSnapshotOptions {
                        trigger: "session_close",
                        include_shared: Some(false),
                        home: None,
                        keep: Some(vault_keep),
                        launch_id: (live_history && !lid_v.is_empty()).then_some(lid_v.as_str()),
                        cancel_flag: Some(jctx.cancel_flag()),
                        progress_cb: Some(&mut cb),
                    },
                ) {
                    Ok(snap) => {
                        let snap_id = snap
                            .get("snapshot_id")
                            .and_then(Value::as_str)
                            .map(str::to_owned);
                        let captured_at = snap
                            .get("created_at")
                            .and_then(Value::as_str)
                            .map(str::to_owned);
                        update_recap_field(
                            &app_v,
                            &lid_v,
                            "vault",
                            build_vault_outcome(
                                "saved",
                                Some(&jid),
                                snap_id.as_deref(),
                                "",
                                captured_at.as_deref(),
                                true,
                            ),
                        );
                        Ok(snap)
                    }
                    Err(err) if err.code == "NO_SAVES" || err.code == "VAULT_NO_SAVES" => {
                        let reason = "No eligible saves found.";
                        update_recap_field(
                            &app_v,
                            &lid_v,
                            "vault",
                            build_vault_outcome("no_saves", Some(&jid), None, reason, None, true),
                        );
                        Ok(json!({
                            "no_saves": true,
                            "game_id": gid_v,
                            "trigger": "session_close",
                            "reason": reason,
                        }))
                    }
                    Err(err) if err.code == "JOB_CANCELLED" || jctx.is_cancelled() => {
                        let reason = "Save Vault snapshot was cancelled.";
                        update_recap_field(
                            &app_v,
                            &lid_v,
                            "vault",
                            build_vault_outcome("cancelled", Some(&jid), None, reason, None, true),
                        );
                        Err(reason.to_owned())
                    }
                    Err(err) => {
                        let status = if is_permission_error_text(&err.message) {
                            "skipped"
                        } else {
                            "failed"
                        };
                        let reason = if status == "skipped" {
                            "Permission denied accessing save files; automatic backup skipped."
                                .to_owned()
                        } else {
                            err.message.clone()
                        };
                        update_recap_field(
                            &app_v,
                            &lid_v,
                            "vault",
                            build_vault_outcome(status, Some(&jid), None, &reason, None, true),
                        );
                        Err(reason)
                    }
                }
            },
        ) {
            Ok(job) => {
                let jid = job
                    .get("job_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                reservation.attach_job(&jid);
                vault_job_id = Some(jid.clone());
                build_vault_outcome("running", Some(&jid), None, "Backing up saves", None, true)
            }
            Err(err) => build_vault_outcome("failed", None, None, &err, None, true),
        }
    } else {
        build_vault_outcome("off", None, None, "", None, false)
    };

    let mut zip_job_id: Option<String> = None;
    if run_zip {
        let mut input_meta = Map::new();
        input_meta.insert("game_id".into(), Value::String(game_id.clone()));
        input_meta.insert("trigger".into(), Value::String("session_close".to_owned()));
        if history_enabled && !launch_id.is_empty() {
            input_meta.insert("launch_id".into(), Value::String(launch_id.clone()));
        }
        let job_name = format!("saves-backup:{game_id}");
        let app_z = Arc::clone(app);
        let gid_z = game_id.clone();
        let lid_z = launch_id.clone();
        let fp_z = enqueue_fp.clone();
        let res_z = Arc::clone(&reservation);
        zip_outcome = match app.jobs.submit(
            &job_name,
            false,
            Some("saves.backup"),
            Some(&Value::Object(input_meta)),
            move |jctx| {
                let _hold_guard = res_z;
                let jid = jctx.job_id.clone();
                if jctx.is_cancelled() {
                    update_recap_field(
                        &app_z,
                        &lid_z,
                        "zip_backup",
                        build_zip_outcome(
                            "cancelled",
                            Some(&jid),
                            None,
                            "Save backup was cancelled.",
                            None,
                            true,
                        ),
                    );
                    return Err("Save backup was cancelled.".to_owned());
                }
                let Some((live_game, live_settings)) = resolve_game_by_id(&app_z, &gid_z) else {
                    let reason = "Game was removed before on-close backup ran.";
                    update_recap_field(
                        &app_z,
                        &lid_z,
                        "zip_backup",
                        build_zip_outcome("skipped", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_z,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                };
                let still_enabled = live_settings
                    .get("save_management_enabled")
                    .and_then(Value::as_bool)
                    .unwrap_or(true)
                    && live_settings
                        .get("backup_on_close")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                if !still_enabled {
                    let reason = "Backup on close was disabled before backup started.";
                    update_recap_field(
                        &app_z,
                        &lid_z,
                        "zip_backup",
                        build_zip_outcome("off", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_z,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                }
                if save_paths_fingerprint(&live_game) != fp_z {
                    let reason = "Game save paths changed before on-close backup started.";
                    update_recap_field(
                        &app_z,
                        &lid_z,
                        "zip_backup",
                        build_zip_outcome("skipped", Some(&jid), None, reason, None, false),
                    );
                    return Ok(json!({
                        "skipped": true,
                        "game_id": gid_z,
                        "trigger": "session_close",
                        "reason": reason,
                    }));
                }
                jctx.progress(json!({
                    "current": 0,
                    "total": 1,
                    "message": "Backing up saves to ZIP archive",
                }));
                let root = app_z.data_dir.join("save-backups");
                match backup_saves_cancellable(
                    &live_game,
                    &root,
                    "on-close",
                    false,
                    None,
                    None,
                    None,
                    Some(jctx.cancel_flag()),
                ) {
                    Ok(Some(archive)) => {
                        let removed = enforce_backup_limit(&live_game, &root, backup_limit);
                        let backup_name = archive
                            .file_name()
                            .and_then(|s| s.to_str())
                            .unwrap_or("")
                            .to_owned();
                        let captured_at = Timestamp::now().to_string();
                        update_recap_field(
                            &app_z,
                            &lid_z,
                            "zip_backup",
                            build_zip_outcome(
                                "saved",
                                Some(&jid),
                                Some(&backup_name),
                                "",
                                Some(&captured_at),
                                true,
                            ),
                        );
                        Ok(json!({
                            "backup": backup_name,
                            "trimmed": removed,
                            "game_id": gid_z,
                            "created_at": captured_at,
                            "trigger": "session_close",
                        }))
                    }
                    Ok(None) | Err(SaveError::NotFound(_)) => {
                        let reason = "No configured save paths currently exist.";
                        update_recap_field(
                            &app_z,
                            &lid_z,
                            "zip_backup",
                            build_zip_outcome("no_saves", Some(&jid), None, reason, None, true),
                        );
                        Ok(json!({
                            "no_saves": true,
                            "game_id": gid_z,
                            "trigger": "session_close",
                            "reason": reason,
                        }))
                    }
                    Err(SaveError::Cancelled(_)) => {
                        let reason = "Save backup was cancelled.";
                        update_recap_field(
                            &app_z,
                            &lid_z,
                            "zip_backup",
                            build_zip_outcome("cancelled", Some(&jid), None, reason, None, true),
                        );
                        Err(reason.to_owned())
                    }
                    Err(err) => {
                        let msg = err.to_string();
                        let status = if is_permission_error_text(&msg) {
                            "skipped"
                        } else {
                            "failed"
                        };
                        let reason = if status == "skipped" {
                            "Permission denied accessing save files; automatic backup skipped."
                                .to_owned()
                        } else {
                            msg
                        };
                        update_recap_field(
                            &app_z,
                            &lid_z,
                            "zip_backup",
                            build_zip_outcome(status, Some(&jid), None, &reason, None, true),
                        );
                        Err(reason)
                    }
                }
            },
        ) {
            Ok(job) => {
                let jid = job
                    .get("job_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                reservation.attach_job(&jid);
                zip_job_id = Some(jid.clone());
                build_zip_outcome("running", Some(&jid), None, "Backing up saves", None, true)
            }
            Err(err) => build_zip_outcome("failed", None, None, &err, None, true),
        };
    }

    // Drop our local Arc clone; queued worker(s) keep the reservation alive until terminal.
    drop(reservation);

    PostSessionSaveResult {
        vault: vault_outcome,
        zip_backup: zip_outcome,
        vault_job_id,
        zip_job_id,
    }
}
