//! Save Vault HTTP handlers (`handlers/savevault.py`, ADR 0109).

use std::sync::Arc;

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_runtime::SaveOperationConflict;
use openbox_sync::save_vault::{
    CreateSnapshotOptions, DEFAULT_KEEP, RestoreSnapshotOptions, clamp_keep,
    create_snapshot_with_options, delete_snapshot, diff_snapshot_with_options,
    list_snapshots_filtered, resolve_game_save_roots, restore_snapshot_with_options, vault_status,
};
use serde_json::{Map, Value, json};

use crate::handlers::projection::find_game_index_in_state;
use crate::handlers::shared::{RequestCtx, bool_field, str_field};
use crate::middleware::{api_error_response, json_response, state_error_response};

fn save_mgmt_enabled(state: &Value) -> bool {
    state
        .get("settings")
        .and_then(|s| s.get("save_management_enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true)
}

fn conflict_to_api_error(conflict: SaveOperationConflict) -> ApiError {
    match conflict {
        SaveOperationConflict::GameRunning { game_id } => ApiError::new(
            409,
            "SAVE_OPERATION_CONFLICT",
            "Cannot restore saves while this game is running.",
        )
        .with_detail(json!({"kind": "game_running", "game_id": game_id})),
        SaveOperationConflict::ActiveSaveOp(op) => {
            let msg = SaveOperationConflict::ActiveSaveOp(op.clone()).message();
            ApiError::new(409, "SAVE_OPERATION_IN_PROGRESS", msg).with_detail(json!({
                "kind": op.kind,
                "label": op.label,
                "job_ids": op.job_ids,
                "game_id": op.game_id,
                "launch_id": op.launch_id,
            }))
        }
    }
}

fn game_from_query(state: &Value, ctx: &RequestCtx<'_>) -> Result<Value, ApiError> {
    let mut payload = Map::new();
    if let Some(gid) = ctx.query_first("game_id") {
        payload.insert("game_id".into(), Value::String(gid));
    }
    if let Some(id_s) = ctx.query_first("id") {
        if let Ok(n) = id_s.parse::<i64>() {
            payload.insert("id".into(), json!(n));
        } else {
            payload.insert("id".into(), Value::String(id_s));
        }
    }
    let idx = find_game_index_in_state(state, &payload)
        .map_err(|_| ApiError::game_not_found("Game not found."))?;
    state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|a| a.get(idx))
        .cloned()
        .ok_or_else(|| ApiError::game_not_found("Game not found."))
}

fn game_from_payload(state: &Value, payload: &Map<String, Value>) -> Result<Value, ApiError> {
    let idx = find_game_index_in_state(state, payload)
        .map_err(|_| ApiError::game_not_found("Game not found."))?;
    state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|a| a.get(idx))
        .cloned()
        .ok_or_else(|| ApiError::game_not_found("Game not found."))
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/saves/vault" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false, "snapshots": []}),
                    ctx.instance,
                ));
            }
            let game_id = if ctx.query_first("id").is_some() || ctx.query_first("game_id").is_some()
            {
                match game_from_query(&state, ctx) {
                    Ok(g) => g
                        .get("game_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    Err(err) => {
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                String::new()
            };
            let launch_id = ctx
                .query_first("launch_id")
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty());
            let snapshots =
                list_snapshots_filtered(&ctx.app.data_dir, &game_id, launch_id.as_deref());
            let status = vault_status(&ctx.app.data_dir, &game_id, state.get("settings"));
            Some(json_response(
                StatusCode::OK,
                &json!({"enabled": true, "snapshots": snapshots, "status": status}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/vault/status" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false, "snapshots": 0, "bytes": 0, "games": 0}),
                    ctx.instance,
                ));
            }
            let game_id = if ctx.query_first("id").is_some() || ctx.query_first("game_id").is_some()
            {
                match game_from_query(&state, ctx) {
                    Ok(g) => g
                        .get("game_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    Err(err) => {
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                String::new()
            };
            let mut status = vault_status(&ctx.app.data_dir, &game_id, state.get("settings"));
            if let Some(m) = status.as_object_mut() {
                m.insert("enabled".into(), Value::Bool(true));
                if !game_id.is_empty()
                    && let Some(active) = ctx.app.registry.active_save_op(&game_id)
                {
                    m.insert(
                        "active_operation".into(),
                        json!({
                            "kind": active.kind,
                            "label": active.label,
                            "job_ids": active.job_ids,
                            "launch_id": active.launch_id,
                        }),
                    );
                }
            }
            Some(json_response(StatusCode::OK, &status, ctx.instance))
        }
        "/api/v2/saves/vault/diff" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let game = match game_from_query(&state, ctx) {
                Ok(g) => g,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let snapshot_id = ctx.query_first("snapshot_id").unwrap_or_default();
            let snapshot_id = snapshot_id.trim();
            if snapshot_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("snapshot_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let include_removals = ctx.query_first("include_removals").is_some_and(|v| {
                matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes")
            });
            match diff_snapshot_with_options(
                &ctx.app.data_dir,
                &game,
                snapshot_id,
                include_removals,
                None,
            ) {
                Ok(diff) => Some(json_response(StatusCode::OK, &diff, ctx.instance)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/saves/vault/snapshot" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let game = match game_from_payload(&state, payload) {
                Ok(g) => g,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let game_id = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let trigger = {
                let t = str_field(payload, "trigger");
                if t.is_empty() {
                    "manual".to_owned()
                } else {
                    t.to_owned()
                }
            };
            if !matches!(
                trigger.as_str(),
                "manual" | "session_close" | "auto" | "pre-restore"
            ) {
                return Some(api_error_response(
                    &ApiError::bad_request("Unsupported Save Vault trigger."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let vault_enabled = state
                .get("settings")
                .and_then(|s| s.get("save_vault_enabled"))
                .and_then(Value::as_bool)
                .unwrap_or(true);
            if matches!(trigger.as_str(), "session_close" | "auto") && !vault_enabled {
                return Some(api_error_response(
                    &ApiError::bad_request("Automatic Save Vault snapshots are disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let history_enabled = state
                .get("settings")
                .and_then(|s| s.get("track_session_history"))
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let launch_id = if trigger == "session_close" && history_enabled {
                let lid = str_field(payload, "launch_id").trim().to_owned();
                (!lid.is_empty()).then_some(lid)
            } else {
                None
            };
            let keep = clamp_keep(
                state
                    .get("settings")
                    .and_then(|s| s.get("save_vault_keep"))
                    .and_then(Value::as_i64),
                DEFAULT_KEEP,
            );
            let include_shared = matches!(trigger.as_str(), "manual" | "pre-restore");
            if let Err(err) = resolve_game_save_roots(&game, include_shared, None) {
                return Some(api_error_response(&err, ctx.request_id, ctx.instance));
            }

            let block_if_running = matches!(trigger.as_str(), "session_close" | "auto");
            let reservation = if !game_id.is_empty() {
                match ctx.app.registry.try_reserve_save_op(
                    &game_id,
                    if trigger == "session_close" {
                        "finalizing_backup"
                    } else {
                        "manual_backup"
                    },
                    launch_id.as_deref().unwrap_or(""),
                    "Creating Save Vault snapshot",
                    block_if_running,
                    launch_id.as_deref(),
                ) {
                    Ok(g) => Some(Arc::new(g)),
                    Err(conflict) => {
                        return Some(api_error_response(
                            &conflict_to_api_error(conflict),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                None
            };

            let data_dir = ctx.app.data_dir.clone();
            let name = format!(
                "save-vault-snapshot:{}",
                if game_id.is_empty() { "game" } else { &game_id }
            );
            let gid_ret = game_id.clone();
            let res_worker = reservation.clone();
            let job = match ctx.app.jobs.submit(&name, false, None, None, move |jctx| {
                let _hold = res_worker;
                let mut cb = |cur: usize, total: usize| {
                    jctx.progress(json!({
                        "current": cur,
                        "total": total,
                        "message": "Snapshotting saves",
                    }));
                };
                create_snapshot_with_options(
                    &data_dir,
                    &game,
                    CreateSnapshotOptions {
                        trigger: &trigger,
                        include_shared: Some(include_shared),
                        home: None,
                        keep: Some(keep),
                        launch_id: launch_id.as_deref(),
                        cancel_flag: Some(jctx.cancel_flag()),
                        progress_cb: Some(&mut cb),
                    },
                )
                .map_err(|e| e.message)
            }) {
                Ok(j) => j,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if let (Some(guard), Some(jid)) = (reservation, job["job_id"].as_str()) {
                guard.attach_job(jid);
            }
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "queued", "job_id": job["job_id"], "game_id": gid_ret}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/vault/restore" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let game = match game_from_payload(&state, payload) {
                Ok(g) => g,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let game_id = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let snapshot_id = str_field(payload, "snapshot_id").to_owned();
            if snapshot_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("snapshot_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let dry_run = bool_field(payload, "dry_run");
            let skip_safety = bool_field(payload, "skip_safety");
            let include_removals = bool_field(payload, "include_removals");
            let expected_preview_digest = {
                let d = str_field(payload, "expected_preview_digest")
                    .trim()
                    .to_owned();
                (!d.is_empty()).then_some(d)
            };
            let data_dir = ctx.app.data_dir.clone();

            // Dry-run is strictly read-only and does not acquire per-game exclusion.
            if dry_run {
                return match restore_snapshot_with_options(
                    &data_dir,
                    &game,
                    &snapshot_id,
                    RestoreSnapshotOptions {
                        dry_run: true,
                        skip_safety: false,
                        include_removals,
                        expected_preview_digest: None,
                        home: None,
                        cancel_flag: None,
                        progress_cb: None,
                    },
                ) {
                    Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                    Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
                };
            }

            // Real restore: acquire per-game exclusion against launch, close-time backup,
            // scheduled vault pass, and any competing restore.
            let reservation = if !game_id.is_empty() {
                match ctx.app.registry.try_reserve_save_op(
                    &game_id,
                    "restoring_saves",
                    "",
                    "Restoring saves",
                    true,
                    None,
                ) {
                    Ok(g) => Some(Arc::new(g)),
                    Err(conflict) => {
                        return Some(api_error_response(
                            &conflict_to_api_error(conflict),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                None
            };

            // Validate snapshot, current roots, preview freshness, and safety requirement up front.
            let pre_diff = match diff_snapshot_with_options(
                &data_dir,
                &game,
                &snapshot_id,
                include_removals,
                None,
            ) {
                Ok(d) => d,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let would_change = pre_diff
                .get("would_change")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            if skip_safety && would_change {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "A verified pre-restore safety snapshot is required when live save files would change.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if let Some(ref expected) = expected_preview_digest {
                let actual = pre_diff
                    .get("preview_digest")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                if expected != actual {
                    return Some(api_error_response(
                        &ApiError::preview_stale(
                            "Live saves changed since preview. Review the updated diff before restoring.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            }

            let name = format!(
                "save-vault-restore:{}",
                if game_id.is_empty() { "game" } else { &game_id }
            );
            let snap_ret = snapshot_id.clone();
            let res_worker = reservation.clone();
            let job = match ctx.app.jobs.submit(&name, false, None, None, move |jctx| {
                let _hold = res_worker;
                let mut cb = |cur: usize, total: usize| {
                    jctx.progress(json!({
                        "current": cur,
                        "total": total,
                        "message": "Restoring saves",
                    }));
                };
                restore_snapshot_with_options(
                    &data_dir,
                    &game,
                    &snapshot_id,
                    RestoreSnapshotOptions {
                        dry_run: false,
                        skip_safety: false,
                        include_removals,
                        expected_preview_digest: expected_preview_digest.as_deref(),
                        home: None,
                        cancel_flag: Some(jctx.cancel_flag()),
                        progress_cb: Some(&mut cb),
                    },
                )
                .map_err(|e| e.message)
            }) {
                Ok(j) => j,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if let (Some(guard), Some(jid)) = (reservation, job["job_id"].as_str()) {
                guard.attach_job(jid);
            }
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "queued", "job_id": job["job_id"], "snapshot_id": snap_ret}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/vault/delete" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_mgmt_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let snapshot_id = str_field(payload, "snapshot_id");
            if snapshot_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("snapshot_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let game = if payload.get("id").is_some_and(|v| !v.is_null())
                || !str_field(payload, "game_id").is_empty()
            {
                match game_from_payload(&state, payload) {
                    Ok(g) => Some(g),
                    Err(err) => {
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                None
            };
            match delete_snapshot(&ctx.app.data_dir, game.as_ref(), snapshot_id) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::sync::Arc;

    use axum::body::Body;
    use axum::http::{Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use openbox_core::default_state;
    use openbox_runtime::AppState;
    use openbox_sync::save_vault::{CreateSnapshotOptions, create_snapshot_with_options};
    use serde_json::{Value, json};
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    fn setup_http(dir: &std::path::Path) -> (axum::Router, Arc<AppState>, std::path::PathBuf) {
        fs::write(dir.join("index.html"), "<!doctype html>").unwrap();
        let save_dir = dir.join("saves");
        fs::create_dir_all(&save_dir).unwrap();
        fs::write(save_dir.join("slot1.sav"), b"ORIG-SAVE-V1").unwrap();

        let app = AppState::new(
            Some(dir.join("data")),
            dir.to_path_buf(),
            Some("tok-vault".to_owned()),
        );
        let mut st = default_state();
        st["games"] = json!([
            {
                "game_id": "g-1",
                "name": "Hollow Knight",
                "platform": "PC",
                "save_paths": [save_dir.to_string_lossy()],
            },
            {
                "game_id": "g-2",
                "name": "Celeste",
                "platform": "PC",
                "save_paths": [],
            }
        ]);
        app.store.save(&st).unwrap();
        let router = build_router(HttpState::new(Arc::clone(&app), None));
        (router, app, save_dir)
    }

    async fn req_json(
        router: &axum::Router,
        method: Method,
        uri: &str,
        body: Option<Value>,
    ) -> (StatusCode, Value) {
        let builder = Request::builder()
            .method(method)
            .uri(uri)
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", "tok-vault");
        let req = match body {
            Some(v) => builder
                .header("Content-Type", "application/json")
                .body(Body::from(serde_json::to_vec(&v).unwrap()))
                .unwrap(),
            None => builder.body(Body::empty()).unwrap(),
        };
        let resp = router.clone().oneshot(req).await.unwrap();
        let status = resp.status();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        (status, serde_json::from_slice(&bytes).unwrap())
    }

    async fn wait_job_done(app: &AppState, jid: &str) -> Value {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            let op = app.operations.get(jid).unwrap();
            let st = op["state"].as_str().unwrap_or("");
            if !matches!(st, "queued" | "running" | "cancelling") {
                return op;
            }
            assert!(std::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    }

    #[tokio::test]
    async fn vault_http_launch_filter_skip_safety_rejection_stale_preview_and_exclusion() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app, save_dir) = setup_http(dir.path());
        let state = app.load_state_view().unwrap();
        let game = &state["games"][0];

        // Create one manual snapshot and one close-triggered snapshot linked to launch_id
        let manual = create_snapshot_with_options(
            &app.data_dir,
            game,
            CreateSnapshotOptions {
                trigger: "manual",
                include_shared: Some(true),
                ..Default::default()
            },
        )
        .unwrap();
        let close_snap = create_snapshot_with_options(
            &app.data_dir,
            game,
            CreateSnapshotOptions {
                trigger: "session_close",
                include_shared: Some(false),
                launch_id: Some("run-777"),
                ..Default::default()
            },
        )
        .unwrap();
        let snap_id = close_snap["snapshot_id"].as_str().unwrap().to_owned();
        assert_ne!(manual["snapshot_id"], close_snap["snapshot_id"]);

        // Strict launch_id filter returns ONLY the matching launch snapshot
        let (st, list_matched) = req_json(
            &router,
            Method::GET,
            "/api/v2/saves/vault?game_id=g-1&launch_id=run-777",
            None,
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(list_matched["snapshots"].as_array().unwrap().len(), 1);
        assert_eq!(list_matched["snapshots"][0]["id"], json!(snap_id));

        let (st, list_miss) = req_json(
            &router,
            Method::GET,
            "/api/v2/saves/vault?game_id=g-1&launch_id=run-other",
            None,
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert!(list_miss["snapshots"].as_array().unwrap().is_empty());

        // Modify live file and run dry-run preview (read-only)
        fs::write(save_dir.join("slot1.sav"), b"MUTATED-LIVE").unwrap();
        let (st, dry) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({"game_id": "g-1", "snapshot_id": snap_id, "dry_run": true})),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "dry-run restore failed: {dry}");
        assert_eq!(dry["would_change"], json!(true));
        let digest = dry["preview_digest"].as_str().unwrap().to_owned();

        // Real restore rejects skip_safety=true when live files would change
        let (st, bad_skip) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({
                "game_id": "g-1",
                "snapshot_id": snap_id,
                "dry_run": false,
                "skip_safety": true,
                "expected_preview_digest": digest,
            })),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(bad_skip["code"], json!("BAD_REQUEST"));

        // Real restore rejects stale preview_digest with 409 PREVIEW_STALE
        let (st, stale) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({
                "game_id": "g-1",
                "snapshot_id": snap_id,
                "dry_run": false,
                "expected_preview_digest": "wrong-digest",
            })),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(stale["code"], json!("PREVIEW_STALE"));

        // Active running session blocks real restore with 409, while dry-run STILL works!
        app.registry
            .lock()
            .running
            .insert("run-active".into(), json!({"stable_game_id": "g-1"}));
        let (st, blocked) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({
                "game_id": "g-1",
                "snapshot_id": snap_id,
                "dry_run": false,
                "expected_preview_digest": digest,
            })),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(blocked["code"], json!("SAVE_OPERATION_CONFLICT"));

        let (st_dry, _) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({"game_id": "g-1", "snapshot_id": snap_id, "dry_run": true})),
        )
        .await;
        assert_eq!(st_dry, StatusCode::OK);
        app.registry.lock().running.remove("run-active");

        // Now perform real restore and verify restored bytes + safety snapshot + job result!
        let (st, queued) = req_json(
            &router,
            Method::POST,
            "/api/v2/saves/vault/restore",
            Some(json!({
                "game_id": "g-1",
                "snapshot_id": snap_id,
                "dry_run": false,
                "expected_preview_digest": digest,
            })),
        )
        .await;
        assert_eq!(st, StatusCode::ACCEPTED);
        let jid = queued["job_id"].as_str().unwrap();
        let op = wait_job_done(&app, jid).await;
        assert_eq!(op["state"], json!("done"));
        assert_eq!(op["result"]["counts"]["restored"], json!(1));
        assert_eq!(op["result"]["counts"]["error"], json!(0));
        assert!(op["result"]["safety_snapshot_id"].as_str().is_some());
        assert_eq!(
            fs::read(save_dir.join("slot1.sav")).unwrap(),
            b"ORIG-SAVE-V1"
        );
        assert!(app.registry.active_save_op("g-1").is_none());
    }
}
