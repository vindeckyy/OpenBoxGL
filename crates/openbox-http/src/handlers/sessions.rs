//! Session lifecycle, launch, running/history, recap, Big Box mode, and state recovery routes.
//! Mirrors `handlers/sessions.py`.

use std::collections::HashSet;
use std::path::Path;
use std::process::{Command, Stdio};

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_emulators::{
    control_game_session, resolve_game_from_payload, start_game, tokens::build_launch_args,
};
use openbox_platform::{
    apply_scrubbed_env, expand_user, open_path, split_command, user_symlink_component,
};
use serde_json::{Map, Value, json};

use crate::handlers::shared::{RequestCtx, bool_field, str_field};
use crate::middleware::{api_error_response, json_response, state_error_response};

/// True when this history row recorded a session whose recap was suppressed.
///
/// The flag is persisted with the row so the post-restart history fallback cannot
/// serve a session the user asked never to see a recap for (RH-124).
fn history_row_recap_suppressed(entry: &Value) -> bool {
    entry
        .get("recap_suppressed")
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

fn build_history_fallback_recap(
    state: &Value,
    entry: &Value,
    root_dir: &Path,
    data_dir: &Path,
) -> Value {
    let gid = entry.get("game_id").and_then(Value::as_str).unwrap_or("");
    let lid = entry.get("launch_id").and_then(Value::as_str).unwrap_or("");
    let matched_game = if !gid.is_empty() {
        state
            .get("games")
            .and_then(Value::as_array)
            .and_then(|arr| {
                arr.iter()
                    .find(|g| g.get("game_id").and_then(Value::as_str) == Some(gid))
            })
    } else {
        None
    };
    let game_missing = matched_game.is_none();
    let static_dir = root_dir.join("static");
    let vault_outcome = if !gid.is_empty() && !lid.is_empty() {
        if let Some(snap) = openbox_sync::save_vault::find_snapshot_for_launch(data_dir, gid, lid) {
            let sid = snap.get("id").and_then(Value::as_str);
            let cat = snap.get("created_at").and_then(Value::as_str);
            openbox_sync::post_session::build_vault_outcome("saved", None, sid, "", cat, true)
        } else {
            openbox_sync::post_session::build_vault_outcome("unknown", None, None, "", None, false)
        }
    } else {
        openbox_sync::post_session::build_vault_outcome("unknown", None, None, "", None, false)
    };
    let checkpoint_outcome =
        openbox_sync::post_session::build_checkpoint_outcome("unknown", None, "", None, false);
    let zip_outcome =
        openbox_sync::post_session::build_zip_outcome("unknown", None, None, "", None, false);
    let exit_code = entry.get("exit_code").and_then(Value::as_i64).unwrap_or(0);
    let timed_out = entry
        .get("timed_out")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let exit_kind = entry
        .get("outcome")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(if timed_out {
            "timed_out"
        } else if exit_code == 0 {
            "clean"
        } else if exit_code < 0 {
            "signaled"
        } else {
            "failed"
        });
    json!({
        "launch_id": lid,
        "game_id": gid,
        "name": entry
            .get("game")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| matched_game.and_then(|g| g.get("name").and_then(Value::as_str)))
            .unwrap_or("Untitled"),
        "platform": entry
            .get("platform")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| matched_game.and_then(|g| g.get("platform").and_then(Value::as_str)))
            .unwrap_or(""),
        "started_at": entry.get("started").and_then(Value::as_str).unwrap_or(""),
        "stopped_at": entry.get("stopped").and_then(Value::as_str).unwrap_or(""),
        "seconds": entry.get("seconds").and_then(Value::as_i64).unwrap_or(0).max(0),
        "exit_code": exit_code,
        "exit_kind": exit_kind,
        "timed_out": timed_out,
        "partial": true,
        "game_missing": game_missing,
        "progress": matched_game
            .and_then(|g| g.get("progress"))
            .and_then(Value::as_str)
            .unwrap_or(""),
        "screenshots_taken": 0,
        "ra": {
            "tracked": matched_game
                .and_then(|g| g.get("ra_game_id"))
                .and_then(Value::as_str)
                .is_some_and(|s| !s.trim().is_empty()),
            "available": false,
            "baseline": false,
            "earned": 0,
            "earned_hardcore": 0,
            "total": 0,
            "progress_pct": 0.0,
            "mastered": false,
            "earned_delta": 0,
            "earned_hardcore_delta": 0
        },
        "resume_state_available": false,
        "checkpoint": checkpoint_outcome,
        "vault": vault_outcome,
        "zip_backup": zip_outcome,
        "capture": {
            "moment": static_dir.join("moments.js").is_file(),
            "clip": static_dir.join("clips.js").is_file(),
        },
    })
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/running" => {
            let after: u64 = ctx
                .query_first("after")
                .and_then(|s| s.parse().ok())
                .unwrap_or(0);
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let abandoned: Vec<Value> = state
                .get("active_sessions")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter(|s| s.get("status").and_then(Value::as_str) == Some("abandoned"))
                        .cloned()
                        .collect()
                })
                .unwrap_or_default();
            let reg = ctx.app.registry.lock();
            let running: Vec<Value> = reg.running.values().cloned().collect();
            let mut seen_stopped: HashSet<String> = HashSet::new();
            let events: Vec<Value> = reg
                .session_events
                .iter()
                .filter(|ev| ev.get("id").and_then(Value::as_u64).unwrap_or(0) > after)
                .filter(|ev| {
                    if ev.get("kind").and_then(Value::as_str) == Some("stopped") {
                        let lid = ev
                            .get("launch_id")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        if !lid.is_empty() {
                            return seen_stopped.insert(lid.to_owned());
                        }
                    }
                    true
                })
                .cloned()
                .collect();
            let last_event = reg.event_sequence;
            drop(reg);
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "running": running,
                    "abandoned": abandoned,
                    "events": events,
                    "last_event": last_event,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/history" => {
            let limit = ctx
                .query_first("limit")
                .and_then(|s| s.parse::<usize>().ok())
                .unwrap_or(100)
                .clamp(1, 500);
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let history: Vec<Value> = state
                .get("history")
                .and_then(Value::as_array)
                .map(|arr| arr.iter().rev().take(limit).cloned().collect())
                .unwrap_or_default();
            let enabled = state
                .get("settings")
                .and_then(|s| s.get("track_session_history"))
                .and_then(Value::as_bool)
                .unwrap_or(true);
            Some(json_response(
                StatusCode::OK,
                &json!({"history": history, "enabled": enabled}),
                ctx.instance,
            ))
        }
        "/api/v2/history/timeline" => {
            let days: usize = match ctx.query_first("days").filter(|s| !s.trim().is_empty()) {
                None => 90,
                Some(raw) => match raw.trim().parse::<i64>() {
                    Ok(v) if (1..=366).contains(&v) => v as usize,
                    Ok(_) => {
                        return Some(api_error_response(
                            &ApiError::bad_request("days must be between 1 and 366"),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                    Err(_) => {
                        return Some(api_error_response(
                            &ApiError::bad_request("days must be an integer"),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                },
            };
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let groups = openbox_discovery::insights::timeline_groups(&state, days);
            Some(json_response(StatusCode::OK, &groups, ctx.instance))
        }
        "/api/v2/sessions/recap" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state.get("settings").and_then(Value::as_object);
            let track = settings
                .and_then(|s| s.get("track_session_history"))
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let recap_on = settings
                .and_then(|s| s.get("session_recap_enabled"))
                .and_then(Value::as_bool)
                .unwrap_or(true);
            if !track || !recap_on {
                // Invalidate any cached recap whenever privacy/recap toggles are off.
                ctx.app.sse.clear_session_recap();
                return Some(api_error_response(
                    &ApiError::not_found("Session recap is not available."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let requested_launch_id = ctx
                .query_first("launch_id")
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty());

            if let Some(req_lid) = requested_launch_id.as_deref() {
                if ctx.app.sse.is_recap_suppressed(req_lid) {
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some((ref last_lid, recap_eligible)) = ctx.app.sse.last_stopped_launch()
                    && last_lid == req_lid
                    && !recap_eligible
                {
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some(recap) = ctx.app.sse.last_session_recap()
                    && recap.get("launch_id").and_then(Value::as_str) == Some(req_lid)
                {
                    return Some(json_response(StatusCode::OK, &recap, ctx.instance));
                }
                let matched_history =
                    state
                        .get("history")
                        .and_then(Value::as_array)
                        .and_then(|arr| {
                            arr.iter().rev().find(|row| {
                                row.get("launch_id").and_then(Value::as_str) == Some(req_lid)
                            })
                        });
                let Some(entry) = matched_history else {
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                };
                if history_row_recap_suppressed(entry) {
                    // The launch ran with recaps off; the row is history only (RH-124).
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let recap = build_history_fallback_recap(
                    &state,
                    entry,
                    &ctx.app.root_dir,
                    &ctx.app.data_dir,
                );
                return Some(json_response(StatusCode::OK, &recap, ctx.instance));
            }

            if let Some((latest_lid, recap_eligible)) = ctx.app.sse.last_stopped_launch() {
                if !recap_eligible {
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some(recap) = ctx.app.sse.last_session_recap()
                    && recap.get("launch_id").and_then(Value::as_str) == Some(latest_lid.as_str())
                {
                    return Some(json_response(StatusCode::OK, &recap, ctx.instance));
                }
                let matched_last = state
                    .get("history")
                    .and_then(Value::as_array)
                    .and_then(|a| a.last())
                    .filter(|row| {
                        row.get("launch_id").and_then(Value::as_str) == Some(latest_lid.as_str())
                    });
                let Some(entry) = matched_last else {
                    return Some(api_error_response(
                        &ApiError::not_found("No session recap is available."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                };
                let recap = build_history_fallback_recap(
                    &state,
                    entry,
                    &ctx.app.root_dir,
                    &ctx.app.data_dir,
                );
                return Some(json_response(StatusCode::OK, &recap, ctx.instance));
            }

            if let Some(recap) = ctx.app.sse.last_session_recap() {
                return Some(json_response(StatusCode::OK, &recap, ctx.instance));
            }
            // Fallback after server restart / SSE drop: derive partial recap from newest history row
            let Some(last) = state
                .get("history")
                .and_then(Value::as_array)
                .and_then(|a| a.last())
            else {
                return Some(api_error_response(
                    &ApiError::not_found("No session recap is available."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            if history_row_recap_suppressed(last) {
                // The newest session finished with recaps off, so there is no
                // recap for it — never serve an older one in its place (RH-124).
                return Some(api_error_response(
                    &ApiError::not_found("No session recap is available."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let recap =
                build_history_fallback_recap(&state, last, &ctx.app.root_dir, &ctx.app.data_dir);
            Some(json_response(StatusCode::OK, &recap, ctx.instance))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/launch" | "/api/host/launch" => {
            if payload.get("id").is_none() && str_field(payload, "game_id").is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Game id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let (idx, game) = match resolve_game_from_payload(&state, payload) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let gid = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            match start_game(&ctx.app, idx, &gid) {
                Ok(mut res) => {
                    if let Some(obj) = res.as_object_mut() {
                        obj.insert("ok".into(), Value::Bool(true));
                    }
                    Some(json_response(StatusCode::OK, &res, ctx.instance))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/session/control" => {
            let launch_id = str_field(payload, "launch_id");
            let action = str_field(payload, "action");
            match control_game_session(&ctx.app, launch_id, action) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/session/cleanup" => {
            let lid = str_field(payload, "launch_id").to_owned();
            // A frozen/corrupt/unavailable store used to be swallowed, so the caller
            // was told the session was cleaned up when nothing was written (RH-25).
            match ctx.app.transact_state(move |st| {
                if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
                    arr.retain(|s| {
                        s.get("launch_id").and_then(Value::as_str) != Some(lid.as_str())
                    });
                }
                Ok(())
            }) {
                Ok(_) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true}),
                    ctx.instance,
                )),
                Err(err) => Some(state_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/bigbox/mode" => {
            if bool_field(payload, "entering") {
                ctx.app.enter_bigbox();
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "entering": true}),
                    ctx.instance,
                ));
            }
            let mut commands = 0usize;
            if ctx.app.leave_bigbox()
                && let Ok(state) = ctx.app.load_state_view()
                && let Some(arr) = state
                    .get("settings")
                    .and_then(|s| s.get("bigbox_shutdown_commands"))
                    .and_then(Value::as_array)
            {
                for raw in arr {
                    if let Some(cmd) = raw.as_str()
                        && let Ok(mut parts) = split_command(cmd)
                        && !parts.is_empty()
                    {
                        let exe = expand_user(Path::new(&parts[0]));
                        parts[0] = exe.to_string_lossy().into_owned();
                        let mut cmd = Command::new(&parts[0]);
                        cmd.args(&parts[1..])
                            .stdin(Stdio::null())
                            .stdout(Stdio::null())
                            .stderr(Stdio::null());
                        apply_scrubbed_env(&mut cmd);
                        if cmd.spawn().is_ok() {
                            commands += 1;
                        }
                    }
                }
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true, "entering": false, "commands": commands}),
                ctx.instance,
            ))
        }
        "/api/v2/state/recover" => {
            if bool_field(payload, "dry_run") {
                let games = ctx
                    .app
                    .load_state_view()
                    .ok()
                    .and_then(|s| s.get("games").and_then(Value::as_array).map(|a| a.len()))
                    .unwrap_or(0);
                let snaps = ctx.app.store.snapshots();
                return Some(json_response(
                    StatusCode::OK,
                    &json!({
                        "dry_run": true,
                        "backup_available": ctx.app.store.backup_path.is_file(),
                        "snapshots": snaps,
                        "games": games,
                    }),
                    ctx.instance,
                ));
            }
            let snap_name = str_field(payload, "snapshot");
            if !snap_name.is_empty() {
                match ctx.app.store.restore_snapshot(snap_name) {
                    Ok(st) => {
                        ctx.app.bump_media_epoch();
                        let games = st
                            .get("games")
                            .and_then(Value::as_array)
                            .map(|a| a.len())
                            .unwrap_or(0);
                        return Some(json_response(
                            StatusCode::OK,
                            &json!({"ok": true, "games": games, "snapshot": snap_name}),
                            ctx.instance,
                        ));
                    }
                    Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
                }
            }
            match ctx.app.store.recover() {
                Ok(st) => {
                    ctx.app.invalidate_caches();
                    let games = st
                        .get("games")
                        .and_then(Value::as_array)
                        .map(|a| a.len())
                        .unwrap_or(0);
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"ok": true, "games": games}),
                        ctx.instance,
                    ))
                }
                Err(e) => Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/extra/launch" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let (_, game) = match resolve_game_from_payload(&state, payload) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let kind = str_field(payload, "kind");
            if !matches!(kind, "applications" | "versions" | "documents") {
                return Some(api_error_response(
                    &ApiError::bad_request("Unknown extra type."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            // Reject negative / non-integer indexes explicitly: `unwrap_or(usize::MAX)`
            // turned a bad index into a confusing "entry not found" (RH-25).
            let Some(idx) = payload
                .get("index")
                .and_then(Value::as_u64)
                .map(|n| n as usize)
            else {
                return Some(api_error_response(
                    &ApiError::bad_request("index must be a non-negative integer."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let Some(extra) = game
                .get(kind)
                .and_then(Value::as_array)
                .and_then(|a| a.get(idx))
            else {
                return Some(api_error_response(
                    &ApiError::bad_request("Extra entry not found."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let path_str = extra.get("path").and_then(Value::as_str).unwrap_or("");
            let path = expand_user(Path::new(path_str));
            // The entry is launched (and its directory becomes the child's cwd), so it
            // must be a real absolute path: a symlinked or relative target let a
            // hand-edited library point the launcher at anything (RH-25).
            if !path.is_absolute() || path_str.trim().is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Extra path must be absolute."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if user_symlink_component(&path).is_some() {
                return Some(api_error_response(
                    &ApiError::bad_request("Extra path may not contain symlinks."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let path_str = path.to_string_lossy().into_owned();
            let path_str = path_str.as_str();
            let path = path.as_path();
            if !path.is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request("File does not exist."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if kind == "documents" {
                // Documents are stored as approved media paths; re-approve on
                // launch so a hand-edited library cannot make the server open
                // an arbitrary file (`must_exist` also rejects directories).
                let Ok(document) = ctx.app.media_probe.approved_media_path(path_str, true) else {
                    return Some(api_error_response(
                        &ApiError::bad_request("Document path is not an approved media file."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                };
                if let Err(err) = open_path(&document.to_string_lossy()) {
                    return Some(api_error_response(
                        &ApiError::bad_request(err.to_string()),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true}),
                    ctx.instance,
                ));
            }
            let args = if let Some(cmd) = extra
                .get("command")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
            {
                build_launch_args(cmd, &json!({}), Some(path_str), "", "")
            } else {
                vec![path_str.to_owned()]
            };
            if args.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Empty command."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let mut proc = Command::new(&args[0]);
            proc.args(&args[1..])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            apply_scrubbed_env(&mut proc);
            if let Some(parent) = path.parent() {
                proc.current_dir(parent);
            }
            if let Err(err) = proc.spawn() {
                return Some(api_error_response(
                    &ApiError::bad_request(err.to_string()),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true}),
                ctx.instance,
            ))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use axum::body::Body;
    use axum::http::{Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use openbox_core::default_state;
    use openbox_runtime::AppState;
    use serde_json::{Value, json};
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    const TOKEN: &str = "sessions-token";

    fn app_with_game(dir: &tempfile::TempDir, game: Value) -> Arc<AppState> {
        let app = AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some(TOKEN.to_owned()),
        );
        let mut state = default_state();
        state["games"] = json!([game]);
        app.store.save(&state).unwrap();
        app
    }

    async fn post(app: Arc<AppState>, uri: &str, payload: Value) -> (StatusCode, Value) {
        let request = Request::builder()
            .method(Method::POST)
            .uri(uri)
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", TOKEN)
            .header("Content-Type", "application/json")
            .body(Body::from(serde_json::to_vec(&payload).unwrap()))
            .unwrap();
        let response = build_router(HttpState::new(app, None))
            .oneshot(request)
            .await
            .unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    /// RH-25: a bad `index` is a 400, not a wrapped `usize::MAX` "entry not found".
    #[tokio::test]
    async fn extra_launch_rejects_bad_indexes() {
        let dir = tempfile::tempdir().unwrap();
        let doc = dir.path().join("manual.pdf");
        std::fs::write(&doc, b"pdf").unwrap();
        let app = app_with_game(
            &dir,
            json!({
                "game_id": "game-1",
                "name": "Doom",
                "path": "/games/doom.wad",
                "applications": [{"name": "App", "path": doc.to_string_lossy()}],
            }),
        );

        for index in [json!(-1), json!(-3), json!("two"), json!(null)] {
            let (status, body) = post(
                Arc::clone(&app),
                "/api/v2/extra/launch",
                json!({"game_id": "game-1", "kind": "applications", "index": index}),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{index} => {body}");
        }

        // An out-of-range index still reports the missing entry.
        let (status, body) = post(
            Arc::clone(&app),
            "/api/v2/extra/launch",
            json!({"game_id": "game-1", "kind": "applications", "index": 5}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(body["error"], json!("Extra entry not found."));
    }

    /// RH-25: a relative or symlinked extra path is refused before it becomes a cwd.
    #[tokio::test]
    async fn extra_launch_rejects_relative_and_symlinked_paths() {
        let dir = tempfile::tempdir().unwrap();
        let app = app_with_game(
            &dir,
            json!({
                "game_id": "game-1",
                "name": "Doom",
                "path": "/games/doom.wad",
                "applications": [{"name": "App", "path": "relative/app"}],
            }),
        );
        let (status, body) = post(
            Arc::clone(&app),
            "/api/v2/extra/launch",
            json!({"game_id": "game-1", "kind": "applications", "index": 0}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(body["error"], json!("Extra path must be absolute."));
    }

    /// PC-99: an extra must be a launchable file, not a directory.
    #[tokio::test]
    async fn extra_launch_rejects_directories() {
        let dir = tempfile::tempdir().unwrap();
        let folder = dir.path().join("extras");
        std::fs::create_dir_all(&folder).unwrap();
        let app = app_with_game(
            &dir,
            json!({
                "game_id": "game-1",
                "name": "Doom",
                "path": "/games/doom.wad",
                "applications": [{"name": "App", "path": folder.to_string_lossy()}],
            }),
        );
        let (status, body) = post(
            Arc::clone(&app),
            "/api/v2/extra/launch",
            json!({"game_id": "game-1", "kind": "applications", "index": 0}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(body["error"], json!("File does not exist."));
    }

    /// PC-99: documents are stored as approved media paths, so launching one
    /// re-checks the media roots instead of opening any file on disk.
    #[tokio::test]
    async fn extra_launch_requires_approved_documents() {
        let dir = tempfile::tempdir().unwrap();
        let doc = dir.path().join("manual.pdf");
        std::fs::write(&doc, b"pdf").unwrap();
        let app = app_with_game(
            &dir,
            json!({
                "game_id": "game-1",
                "name": "Doom",
                "path": "/games/doom.wad",
                "documents": [{"name": "Manual", "path": doc.to_string_lossy()}],
            }),
        );
        let (status, body) = post(
            Arc::clone(&app),
            "/api/v2/extra/launch",
            json!({"game_id": "game-1", "kind": "documents", "index": 0}),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(
            body["error"],
            json!("Document path is not an approved media file.")
        );
    }

    /// RH-25: Big Box state belongs to the instance, not a process-wide static.
    #[tokio::test]
    async fn bigbox_mode_is_per_instance() {
        let dir = tempfile::tempdir().unwrap();
        let app = app_with_game(
            &dir,
            json!({"game_id": "game-1", "name": "Doom", "path": "/games/doom.wad"}),
        );
        let other_dir = tempfile::tempdir().unwrap();
        let other = app_with_game(
            &other_dir,
            json!({"game_id": "game-1", "name": "Doom", "path": "/games/doom.wad"}),
        );

        let (status, body) = post(
            Arc::clone(&app),
            "/api/v2/bigbox/mode",
            json!({"entering": true}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["entering"], json!(true));

        // Leaving from a different instance must not run this instance's commands.
        let (status, body) = post(
            Arc::clone(&other),
            "/api/v2/bigbox/mode",
            json!({"entering": false}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["commands"], json!(0));

        let (_, body) = post(
            Arc::clone(&app),
            "/api/v2/bigbox/mode",
            json!({"entering": false}),
        )
        .await;
        assert_eq!(body["entering"], json!(false));
    }
}
