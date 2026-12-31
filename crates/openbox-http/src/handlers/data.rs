//! Saves, save tools, documents (frameable), platform videos, netplay lobby, highscores table,
//! and Steam store URI action handlers (`handlers/data.py`).

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};

use axum::http::StatusCode;
use axum::http::header::{CONTENT_DISPOSITION, HeaderValue};
use axum::response::Response;
use openbox_core::ApiError;
use openbox_emulators::highscores::table_for_game;
use openbox_integrations::gameyfin::{
    catalog_gameyfin, default_install_root, gameyfin_settings, install_gameyfin_game,
    test_gameyfin_connection, uninstall_gameyfin_game, validate_gameyfin_id,
};
use openbox_integrations::misc::{export_highscores, import_highscores, read_local_highscores};
use openbox_platform::{open_path, user_symlink_component};
use openbox_runtime::SaveOperationConflict;
use openbox_sync::save_tools::{run_hoard, run_ludusavi, save_tool_status};
use openbox_sync::saves::{
    SaveError, backup_saves_cancellable, discover_save_paths, enforce_backup_limit,
    expand_user_path, extra_save_candidates, inspect_save_backup, list_backup_metadata,
    preview_restore, restore_saves, scan_all_saves,
};
use regex::Regex;
use serde_json::{Map, Value, json};
use url::Url;

use crate::handlers::projection::{find_game_index_in_state, find_game_index_in_state_strict};
use crate::handlers::shared::{RequestCtx, bool_field, str_field};
use crate::middleware::{
    api_error_response, bad_request_response, json_response, state_error_response,
};
use crate::static_files::send_file;

const VIDEO_EXTS: &[&str] = &[".mp4", ".webm", ".ogv", ".ogg", ".mkv"];
/// FE-20: the library background track streams through `/api/v2/bigbox/music`.
const AUDIO_EXTS: &[&str] = &[
    ".mp3", ".ogg", ".oga", ".opus", ".wav", ".flac", ".m4a", ".aac",
];
static HS_SLUG_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^a-z0-9]+").unwrap());

fn save_management_enabled(state: &Value) -> bool {
    state
        .get("settings")
        .and_then(|s| s.get("save_management_enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true)
}

fn game_from_query(state: &Value, ctx: &RequestCtx<'_>) -> Option<(usize, Value)> {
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
    let idx = find_game_index_in_state(state, &payload).ok()?;
    let g = state.get("games")?.as_array()?.get(idx)?.clone();
    Some((idx, g))
}

fn game_from_query_strict(state: &Value, ctx: &RequestCtx<'_>) -> Result<(usize, Value), ApiError> {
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
    let idx = find_game_index_in_state_strict(state, &payload)?;
    let g = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|arr| arr.get(idx))
        .cloned()
        .ok_or_else(|| ApiError::bad_request("Game not found"))?;
    Ok((idx, g))
}

fn game_from_payload(state: &Value, payload: &Map<String, Value>) -> Option<(usize, Value)> {
    let idx = find_game_index_in_state(state, payload).ok()?;
    let g = state.get("games")?.as_array()?.get(idx)?.clone();
    Some((idx, g))
}

fn safe_document_file(raw_path: &str, ctx: &RequestCtx<'_>) -> Result<PathBuf, ApiError> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() {
        return Err(ApiError::document_not_found("Document not found"));
    }
    // Serving must stay inside an approved media root; a registered path from
    // outside it is a read primitive for arbitrary local files (RH-01).
    ctx.app
        .media_probe
        .approved_media_path(trimmed, true)
        .map_err(|_| ApiError::document_not_found("Document not found"))
}

fn sanitize_document_records(items: Option<&Value>) -> Vec<Value> {
    let Some(arr) = items.and_then(Value::as_array) else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            let obj = item.as_object()?;
            let path = obj
                .get("path")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if path.is_empty() {
                return None;
            }
            let name = obj
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .unwrap_or_else(|| {
                    Path::new(path)
                        .file_name()
                        .and_then(|s| s.to_str())
                        .unwrap_or("Document")
                        .to_owned()
                });
            Some(json!({ "name": name, "path": path }))
        })
        .collect()
}

fn clean_document_extras(
    raw: Option<&Value>,
    ctx: &RequestCtx<'_>,
) -> Result<Vec<Value>, ApiError> {
    let Some(arr) = raw.and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for item in arr.iter().take(200) {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let path_raw = obj
            .get("path")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        if path_raw.is_empty() {
            continue;
        }
        let expanded = ctx
            .app
            .media_probe
            .approved_media_path(path_raw, false)
            .map_err(|_| {
                ApiError::bad_request("Document path must be inside an approved media directory.")
            })?;
        let name = obj
            .get("name")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .unwrap_or_else(|| {
                expanded
                    .file_name()
                    .and_then(|s| s.to_str())
                    .unwrap_or("Document")
                    .to_owned()
            });
        out.push(json!({
            "name": name.chars().take(120).collect::<String>(),
            "path": expanded.to_string_lossy(),
        }));
    }
    Ok(out)
}

const GAMEYFIN_PASSWORD_REQUIRED: &str =
    "Re-enter the Gameyfin password to test a different server or account.";

/// Origin triple of a test target, tolerating a missing scheme and unusable input.
fn gameyfin_test_origin(raw: &str) -> Option<(String, String, u16)> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let parsed = Url::parse(trimmed)
        .or_else(|_| Url::parse(&format!("https://{trimmed}")))
        .ok()?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return None;
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return None;
    }
    Some((
        scheme,
        parsed.host_str()?.to_ascii_lowercase(),
        parsed.port_or_known_default()?,
    ))
}

/// Merge a Gameyfin test payload over the saved settings.
///
/// The saved password is only reused while the test targets the saved origin
/// and account. Testing another server requires its own password, so the
/// stored one is never forwarded to a caller-supplied URL.
fn gameyfin_test_settings(
    stored: &Map<String, Value>,
    payload: &Map<String, Value>,
) -> Result<Map<String, Value>, ApiError> {
    let text = |map: &Map<String, Value>, key: &str| -> String {
        map.get(key)
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned()
    };
    let mut settings = stored.clone();
    let supplied_password = payload
        .get("gameyfin_password")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty());
    let stored_password = stored
        .get("gameyfin_password")
        .and_then(Value::as_str)
        .unwrap_or("");
    if !stored_password.is_empty() && !supplied_password {
        let stored_url = text(stored, "gameyfin_url");
        let stored_user = text(stored, "gameyfin_username");
        let target_url = {
            let raw = text(payload, "gameyfin_url");
            if raw.is_empty() {
                stored_url.clone()
            } else {
                raw
            }
        };
        let target_user = {
            let raw = text(payload, "gameyfin_username");
            if raw.is_empty() {
                stored_user.clone()
            } else {
                raw
            }
        };
        let same_origin = match (
            gameyfin_test_origin(&stored_url),
            gameyfin_test_origin(&target_url),
        ) {
            (Some(stored), Some(target)) => stored == target,
            _ => false,
        };
        if !same_origin || target_user != stored_user {
            return Err(ApiError::new(
                400,
                "GAMEYFIN_PASSWORD_REQUIRED",
                GAMEYFIN_PASSWORD_REQUIRED,
            ));
        }
    }
    for (k, v) in payload {
        // A connection test only ever overrides the connection fields; arbitrary
        // keys used to be merged into the settings map the client is built from.
        if !matches!(
            k.as_str(),
            "gameyfin_url" | "gameyfin_username" | "gameyfin_password" | "gameyfin_provider"
        ) {
            continue;
        }
        if k == "gameyfin_password" && v.as_str().is_none_or(|s| s.trim().is_empty()) {
            continue;
        }
        settings.insert(k.clone(), v.clone());
    }
    Ok(settings)
}

fn is_video_file(p: &Path) -> bool {
    let ext = p
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| format!(".{}", s.to_lowercase()))
        .unwrap_or_default();
    VIDEO_EXTS.contains(&ext.as_str()) && p.is_file()
}

fn is_audio_file(p: &Path) -> bool {
    let ext = p
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| format!(".{}", s.to_lowercase()))
        .unwrap_or_default();
    AUDIO_EXTS.contains(&ext.as_str()) && p.is_file()
}

fn inline_document_response(ctx: &RequestCtx<'_>, path: &Path) -> Response {
    let mut resp = send_file(
        ctx.headers,
        path,
        None,
        None,
        true,
        ctx.request_id,
        ctx.instance,
    );
    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("document");
    let safe_name: String = fname
        .chars()
        .map(|c| {
            if matches!(c, '\r' | '\n' | '"') {
                '_'
            } else {
                c
            }
        })
        .collect();
    if let Ok(hv) = HeaderValue::from_str(&format!("inline; filename=\"{safe_name}\"")) {
        resp.headers_mut().insert(CONTENT_DISPOSITION, hv);
    }
    resp
}

fn save_err_to_api(err: SaveError) -> ApiError {
    ApiError::bad_request(err.to_string())
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/saves" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false}),
                    ctx.instance,
                ));
            }
            let Some((_, game)) = game_from_query(&state, ctx) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let backups = list_backup_metadata(&game, &ctx.app.data_dir.join("save-backups"))
                .unwrap_or_default()
                .into_iter()
                .take(200)
                .collect::<Vec<_>>();
            Some(json_response(
                StatusCode::OK,
                &json!({"backups": backups}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/discover" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false}),
                    ctx.instance,
                ));
            }
            let Some((_, game)) = game_from_query(&state, ctx) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let configured: HashSet<String> = game
                .get("save_paths")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect()
                })
                .unwrap_or_default();
            let mut combined = discover_save_paths(&game, None);
            combined.extend(extra_save_candidates(&game, None));
            let candidates: Vec<Value> = combined
                .into_iter()
                .filter(|item| {
                    item.get("path")
                        .and_then(Value::as_str)
                        .is_some_and(|p| !configured.contains(p))
                })
                .collect();
            Some(json_response(
                StatusCode::OK,
                &json!({"candidates": candidates}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/scan" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false}),
                    ctx.instance,
                ));
            }
            let mut games = state
                .get("games")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let found = scan_all_saves(&mut games, None);
            let mut map = Map::new();
            for (idx, paths) in &found {
                map.insert(
                    idx.to_string(),
                    Value::Array(paths.iter().cloned().map(Value::String).collect()),
                );
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"games": Value::Object(map), "count": found.len()}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/manifest" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"enabled": false}),
                    ctx.instance,
                ));
            }
            let (_, game) = match game_from_query_strict(&state, ctx) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let backup_name = ctx.query_first("backup").unwrap_or_default();
            let backup_name = backup_name.trim();
            if backup_name.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("A backup name is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            match inspect_save_backup(&game, &ctx.app.data_dir.join("save-backups"), backup_name) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(err) => Some(api_error_response(
                    &save_err_to_api(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/save-tools/status" => Some(json_response(
            StatusCode::OK,
            &save_tool_status(),
            ctx.instance,
        )),
        "/api/v2/document" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, game)) = game_from_query(&state, ctx) else {
                return Some(api_error_response(
                    &ApiError::document_not_found("Document not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let idx = ctx
                .query_first("index")
                .and_then(|s| s.parse::<usize>().ok());
            let doc_path = idx
                .and_then(|i| game.get("documents")?.as_array()?.get(i))
                .and_then(|d| d.get("path"))
                .and_then(Value::as_str)
                .unwrap_or("");
            match safe_document_file(doc_path, ctx) {
                Ok(p) => Some(inline_document_response(ctx, &p)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/platform/documents" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let platform = ctx.query_first("platform").unwrap_or_default();
            let docs = state
                .get("settings")
                .and_then(|s| s.get("platform_documents"))
                .and_then(Value::as_object);
            let result = if !platform.is_empty() {
                Value::Array(sanitize_document_records(
                    docs.and_then(|d| d.get(&platform)),
                ))
            } else {
                let mut m = Map::new();
                if let Some(d) = docs {
                    for (name, items) in d {
                        m.insert(
                            name.clone(),
                            Value::Array(sanitize_document_records(Some(items))),
                        );
                    }
                }
                Value::Object(m)
            };
            Some(json_response(
                StatusCode::OK,
                &json!({"documents": result}),
                ctx.instance,
            ))
        }
        "/api/v2/platform/document" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let platform = ctx.query_first("platform").unwrap_or_default();
            let idx = ctx
                .query_first("index")
                .and_then(|s| s.parse::<usize>().ok());
            let doc_path = idx
                .and_then(|i| {
                    state
                        .get("settings")?
                        .get("platform_documents")?
                        .get(&platform)?
                        .as_array()?
                        .get(i)
                })
                .and_then(|d| d.get("path"))
                .and_then(Value::as_str)
                .unwrap_or("");
            match safe_document_file(doc_path, ctx) {
                Ok(p) => Some(inline_document_response(ctx, &p)),
                Err(_) => Some(api_error_response(
                    &ApiError::platform_document_not_found("Platform document not found"),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/bigbox/music" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let raw = state
                .get("settings")
                .and_then(|s| s.get("library_music"))
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            let p = match ctx.app.media_probe.approved_media_path(raw, true) {
                Ok(path) => path,
                Err(_) => {
                    return Some(api_error_response(
                        &ApiError::media_not_found("Library music not found"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if !is_audio_file(&p) {
                return Some(api_error_response(
                    &ApiError::media_not_found("Library music not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(send_file(
                ctx.headers,
                &p,
                None,
                None,
                false,
                ctx.request_id,
                ctx.instance,
            ))
        }
        "/api/v2/bigbox/startup-video" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let raw = state
                .get("settings")
                .and_then(|s| s.get("bigbox_startup_video"))
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            let p = match ctx.app.media_probe.approved_media_path(raw, true) {
                Ok(path) => path,
                Err(_) => {
                    return Some(api_error_response(
                        &ApiError::platform_document_not_found("Startup video not found"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if !is_video_file(&p) {
                return Some(api_error_response(
                    &ApiError::platform_document_not_found("Startup video not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(send_file(
                ctx.headers,
                &p,
                None,
                None,
                false,
                ctx.request_id,
                ctx.instance,
            ))
        }
        "/api/v2/platform/videos" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let videos = state
                .get("settings")
                .and_then(|s| s.get("platform_videos"))
                .filter(|v| v.is_object())
                .cloned()
                .unwrap_or_else(|| json!({}));
            Some(json_response(
                StatusCode::OK,
                &json!({"videos": videos}),
                ctx.instance,
            ))
        }
        "/api/v2/platform/video" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let platform = ctx.query_first("platform").unwrap_or_default();
            let platform = platform.trim();
            let raw = state
                .get("settings")
                .and_then(|s| s.get("platform_videos"))
                .and_then(|v| v.get(platform))
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if raw.is_empty() {
                return Some(api_error_response(
                    &ApiError::platform_document_not_found("Platform video not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let p = match ctx.app.media_probe.approved_media_path(raw, true) {
                Ok(path) => path,
                Err(_) => {
                    return Some(api_error_response(
                        &ApiError::platform_document_not_found("Platform video not found"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if !is_video_file(&p) {
                return Some(api_error_response(
                    &ApiError::platform_document_not_found("Platform video not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(send_file(
                ctx.headers,
                &p,
                None,
                None,
                false,
                ctx.request_id,
                ctx.instance,
            ))
        }
        "/api/v2/highscores" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, game)) = game_from_query(&state, ctx) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            Some(json_response(
                StatusCode::OK,
                &json!({"scores": read_local_highscores(&game, None)}),
                ctx.instance,
            ))
        }
        "/api/v2/highscores/table" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, game)) = game_from_query(&state, ctx) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            Some(json_response(
                StatusCode::OK,
                &table_for_game(&game, None),
                ctx.instance,
            ))
        }
        "/api/v2/gameyfin/install/status" => {
            let raw_id = ctx
                .query_first("gameyfin_id")
                .unwrap_or_default()
                .trim()
                .to_owned();
            if raw_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("gameyfin_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let gid = match validate_gameyfin_id(&raw_id) {
                Ok(g) => g,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let job = ctx
                .app
                .install_status(&format!("gameyfin:{gid}"))
                .unwrap_or_else(|| json!({"state": "idle"}));
            Some(json_response(StatusCode::OK, &job, ctx.instance))
        }
        "/api/v2/gameyfin/providers" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state
                .get("settings")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            match catalog_gameyfin(&settings) {
                Ok((_, providers)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"providers": providers}),
                    ctx.instance,
                )),
                Err(e) => Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/saves/backup" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let Some((_, game)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let game_id = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let reservation = if !game_id.is_empty() {
                match ctx.app.registry.try_reserve_save_op(
                    &game_id,
                    "manual_backup",
                    "",
                    "Backing up saves",
                    false,
                    None,
                ) {
                    Ok(g) => Some(Arc::new(g)),
                    Err(conflict) => {
                        let err =
                            ApiError::new(409, "SAVE_OPERATION_IN_PROGRESS", conflict.message());
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                None
            };
            let app = Arc::clone(&ctx.app);
            let name = format!(
                "saves-backup:{}",
                if game_id.is_empty() { "game" } else { &game_id }
            );
            let res_worker = reservation.clone();
            let job = match ctx.app.jobs.submit(&name, false, None, None, move |jctx| {
                let _hold = res_worker;
                let root = app.data_dir.join("save-backups");
                let archive = backup_saves_cancellable(
                    &game,
                    &root,
                    "manual",
                    false,
                    None,
                    None,
                    None,
                    Some(jctx.cancel_flag()),
                )
                .map_err(|e| e.to_string())?
                .ok_or_else(|| "No configured save paths currently exist.".to_owned())?;
                let limit = app
                    .load_state_view()
                    .ok()
                    .and_then(|s| s.get("settings")?.get("save_backup_limit")?.as_u64())
                    .unwrap_or(10) as usize;
                let removed = enforce_backup_limit(&game, &root, limit);
                Ok(json!({
                    "backup": archive.file_name().and_then(|s| s.to_str()).unwrap_or(""),
                    "trimmed": removed,
                    "game_id": game_id,
                }))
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
                &json!({"state": "queued", "job_id": job["job_id"]}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/restore/preview" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let Some((_, game)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let backup_name = str_field(payload, "backup");
            if backup_name.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("A backup name is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let selected = match payload.get("selected") {
                None | Some(Value::Null) => None,
                Some(Value::Array(arr)) => Some(
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect::<Vec<_>>(),
                ),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("selected must be a list of archive paths."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            match preview_restore(
                &game,
                &ctx.app.data_dir.join("save-backups"),
                backup_name,
                selected.as_deref(),
            ) {
                Ok(prev) => Some(json_response(StatusCode::OK, &prev, ctx.instance)),
                Err(err) => Some(api_error_response(
                    &save_err_to_api(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/saves/restore" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let Some((_, game)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let game_id = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let backup_name = str_field(payload, "backup").to_owned();
            if backup_name.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("A backup name is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let dry_run = bool_field(payload, "dry_run");
            let selected = match payload.get("selected") {
                None | Some(Value::Null) => None,
                Some(Value::Array(arr)) => Some(
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(str::to_owned)
                        .collect::<Vec<_>>(),
                ),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("selected must be a list of archive paths."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let root = ctx.app.data_dir.join("save-backups");
            let reservation = if !dry_run && !game_id.is_empty() {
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
                        let code = match &conflict {
                            SaveOperationConflict::GameRunning { .. } => "SAVE_OPERATION_CONFLICT",
                            SaveOperationConflict::ActiveSaveOp(_) => "SAVE_OPERATION_IN_PROGRESS",
                        };
                        let err = ApiError::new(409, code, conflict.message());
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                None
            };
            if !dry_run {
                let preview = match preview_restore(&game, &root, &backup_name, selected.as_deref())
                {
                    Ok(p) => p,
                    Err(err) => {
                        return Some(api_error_response(
                            &save_err_to_api(err),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                };
                if preview
                    .get("conflict")
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
                    && !bool_field(payload, "confirm_conflict")
                {
                    return Some(json_response(
                        StatusCode::CONFLICT,
                        &json!({
                            "error": "Restoring this backup would overwrite local save files.",
                            "code": "SAVE_RESTORE_CONFLICT",
                            "request_id": ctx.request_id,
                            "preview": preview,
                        }),
                        ctx.instance,
                    ));
                }
            }
            let name = format!(
                "saves-restore:{}",
                if game_id.is_empty() { "game" } else { &game_id }
            );
            let res_worker = reservation.clone();
            let job = match ctx.app.jobs.submit(&name, false, None, None, move |_jctx| {
                let _hold = res_worker;
                let res = restore_saves(&game, &root, &backup_name, selected.as_deref(), dry_run)
                    .map_err(|e| e.to_string())?;
                if dry_run {
                    Ok(res)
                } else {
                    Ok(json!({
                        "restored": res.get("archive").and_then(Value::as_str).unwrap_or(""),
                        "game_id": game_id,
                    }))
                }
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
                &json!({"state": "queued", "job_id": job["job_id"]}),
                ctx.instance,
            ))
        }
        "/api/v2/saves/add" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            // A blank path used to resolve to `.` — the server's own working
            // directory — which then passed `exists()` and was persisted into
            // `save_paths`, making later backups zip the server CWD (RH-20).
            let raw_path = str_field(payload, "path");
            if raw_path.trim().is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Save path is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let path = expand_user_path(raw_path);
            if !path.is_absolute() {
                return Some(api_error_response(
                    &ApiError::bad_request("Save path must be an absolute path."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if user_symlink_component(&path).is_some() {
                return Some(api_error_response(
                    &ApiError::bad_request("Save path may not contain symlinks."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !path.exists() {
                return Some(api_error_response(
                    &ApiError::bad_request("Save path does not exist."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let path_str = path.to_string_lossy().into_owned();
            let payload_cloned = payload.clone();
            let path_for_mut = path_str.clone();
            let mut lookup_err: Option<ApiError> = None;
            let res = ctx.app.transact_state(|st| {
                let idx = match find_game_index_in_state_strict(st, &payload_cloned) {
                    Ok(i) => i,
                    Err(err) => {
                        lookup_err = Some(err);
                        return Ok(false);
                    }
                };
                if let Some(g) = st
                    .get_mut("games")
                    .and_then(Value::as_array_mut)
                    .and_then(|a| a.get_mut(idx))
                    .and_then(Value::as_object_mut)
                {
                    let sp = g
                        .entry("save_paths".to_owned())
                        .or_insert_with(|| Value::Array(Vec::new()));
                    if let Some(arr) = sp.as_array_mut()
                        && !arr
                            .iter()
                            .any(|x| x.as_str() == Some(path_for_mut.as_str()))
                    {
                        arr.push(Value::String(path_for_mut));
                    }
                }
                Ok(true)
            });
            match (res, lookup_err) {
                (_, Some(err)) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
                (Ok((_, true)), None) => Some(json_response(
                    StatusCode::OK,
                    &json!({"path": path_str}),
                    ctx.instance,
                )),
                (Ok((_, false)), None) => Some(api_error_response(
                    &ApiError::bad_request("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                )),
                (Err(e), None) => Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/saves/scan/apply" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !save_management_enabled(&state) {
                return Some(api_error_response(
                    &ApiError::bad_request("Save management is disabled."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let app = Arc::clone(&ctx.app);
            let job = match ctx
                .app
                .jobs
                .submit("saves-scan", false, None, None, move |_jctx| {
                    let st = app.load_state().map_err(|e| e.to_string())?;
                    let mut games = st
                        .get("games")
                        .and_then(Value::as_array)
                        .cloned()
                        .unwrap_or_default();
                    let found = scan_all_saves(&mut games, None);
                    let mut found_by_id: Vec<(String, Vec<String>, Map<String, Value>)> =
                        Vec::new();
                    for (idx, paths) in &found {
                        if let Some(g) = games.get(*idx) {
                            let gid = g
                                .get("game_id")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_owned();
                            let srcs = g
                                .get("save_sources")
                                .and_then(Value::as_object)
                                .cloned()
                                .unwrap_or_default();
                            if !gid.is_empty() {
                                found_by_id.push((gid, paths.clone(), srcs));
                            }
                        }
                    }
                    let games_found = found.len();
                    let (_, updated) = app
                        .transact_state(|cur| {
                            let mut upd = 0usize;
                            if let Some(arr) = cur.get_mut("games").and_then(Value::as_array_mut) {
                                for (gid, paths, srcs) in &found_by_id {
                                    if let Some(g) = arr
                                        .iter_mut()
                                        .find(|x| {
                                            x.get("game_id").and_then(Value::as_str)
                                                == Some(gid.as_str())
                                        })
                                        .and_then(Value::as_object_mut)
                                    {
                                        let sp = g
                                            .entry("save_paths".to_owned())
                                            .or_insert_with(|| Value::Array(Vec::new()));
                                        if let Some(sp_arr) = sp.as_array_mut() {
                                            for p in paths {
                                                if !sp_arr
                                                    .iter()
                                                    .any(|v| v.as_str() == Some(p.as_str()))
                                                {
                                                    sp_arr.push(Value::String(p.clone()));
                                                    upd += 1;
                                                }
                                            }
                                        }
                                        let ss = g
                                            .entry("save_sources".to_owned())
                                            .or_insert_with(|| Value::Object(Map::new()));
                                        if let Some(sm) = ss.as_object_mut() {
                                            for (k, v) in srcs {
                                                sm.insert(k.clone(), v.clone());
                                            }
                                        }
                                    }
                                }
                            }
                            Ok(upd)
                        })
                        .map_err(|e| e.to_string())?;
                    Ok(json!({"updated": updated, "games": games_found}))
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
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "queued", "job_id": job["job_id"]}),
                ctx.instance,
            ))
        }
        "/api/v2/save-tools/ludusavi" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut game_name = str_field(payload, "name").to_owned();
            if payload.contains_key("id")
                && game_name.is_empty()
                && let Some((_, g)) = game_from_payload(&state, payload)
            {
                game_name = g
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
            }
            let action = {
                let a = str_field(payload, "action");
                if a.is_empty() { "backup" } else { a }
            };
            let path = {
                let p = str_field(payload, "path");
                if !p.is_empty() {
                    p.to_owned()
                } else {
                    state
                        .get("settings")
                        .and_then(|s| s.get("ludusavi_backup_path"))
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned()
                }
            };
            match run_ludusavi(action, &game_name, &path, true) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err((_, msg)) => Some(bad_request_response(&msg, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/save-tools/hoard" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut game_name = str_field(payload, "name").to_owned();
            if payload.contains_key("id")
                && game_name.is_empty()
                && let Some((_, g)) = game_from_payload(&state, payload)
            {
                game_name = g
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
            }
            let action = {
                let a = str_field(payload, "action");
                if a.is_empty() { "backup" } else { a }
            };
            match run_hoard(action, &game_name) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err((_, msg)) => Some(bad_request_response(&msg, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/platform/documents" => {
            let platform = str_field(payload, "platform").to_owned();
            if platform.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Platform is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let docs = match clean_document_extras(payload.get("documents"), ctx) {
                Ok(d) => d,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            if bool_field(payload, "reorder") {
                let state = match ctx.app.load_state_view() {
                    Ok(s) => s,
                    Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
                };
                let mut cur_paths: Vec<String> = state
                    .get("settings")
                    .and_then(|s| s.get("platform_documents"))
                    .and_then(|pd| pd.get(&platform))
                    .and_then(Value::as_array)
                    .map(|a| {
                        a.iter()
                            .filter_map(|x| {
                                x.get("path").and_then(Value::as_str).map(str::to_owned)
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let mut new_paths: Vec<String> = docs
                    .iter()
                    .filter_map(|x| x.get("path").and_then(Value::as_str).map(str::to_owned))
                    .collect();
                cur_paths.sort();
                new_paths.sort();
                if cur_paths != new_paths {
                    return Some(api_error_response(
                        &ApiError::bad_request(
                            "Reordering cannot add or remove platform documents.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            }
            let count = docs.len();
            let plat_c = platform.clone();
            if let Err(e) = ctx.app.transact_state(|st| {
                if let Some(root) = st.as_object_mut() {
                    let set = root
                        .entry("settings".to_owned())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if let Some(sm) = set.as_object_mut() {
                        let pd = sm
                            .entry("platform_documents".to_owned())
                            .or_insert_with(|| Value::Object(Map::new()));
                        if let Some(pm) = pd.as_object_mut() {
                            pm.insert(plat_c, Value::Array(docs));
                        }
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"saved": platform, "count": count}),
                ctx.instance,
            ))
        }
        "/api/v2/platform/videos" => {
            let platform = str_field(payload, "platform").to_owned();
            if platform.is_empty() || platform.chars().count() > 80 {
                return Some(api_error_response(
                    &ApiError::bad_request("Platform is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if bool_field(payload, "clear") {
                let plat_c = platform.clone();
                if let Err(e) = ctx.app.transact_state(|st| {
                    if let Some(pv) = st
                        .get_mut("settings")
                        .and_then(|s| s.get_mut("platform_videos"))
                        .and_then(Value::as_object_mut)
                    {
                        pv.remove(&plat_c);
                    }
                    Ok(())
                }) {
                    return Some(state_error_response(&e, ctx.request_id, ctx.instance));
                }
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"platform": platform, "path": ""}),
                    ctx.instance,
                ));
            }
            let raw_path = str_field(payload, "path");
            let p = match ctx.app.media_probe.approved_media_path(raw_path, true) {
                Ok(ok) if is_video_file(&ok) => ok,
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request(
                            "Platform video must be an existing video file inside an approved media root.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let p_str = p.to_string_lossy().into_owned();
            let plat_c = platform.clone();
            let ps_c = p_str.clone();
            if let Err(e) = ctx.app.transact_state(|st| {
                if let Some(root) = st.as_object_mut() {
                    let set = root
                        .entry("settings".to_owned())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if let Some(sm) = set.as_object_mut() {
                        let pv = sm
                            .entry("platform_videos".to_owned())
                            .or_insert_with(|| Value::Object(Map::new()));
                        if let Some(pm) = pv.as_object_mut() {
                            pm.insert(plat_c, Value::String(ps_c));
                        }
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"platform": platform, "path": p_str}),
                ctx.instance,
            ))
        }
        "/api/v2/steam/action" => {
            let app_id = str_field(payload, "app_id");
            let parsed = app_id.parse::<u64>().ok();
            if app_id.is_empty()
                || !app_id.chars().all(|c| c.is_ascii_digit())
                || parsed.is_none_or(|n| n == 0 || n >= 100_000_000)
            {
                return Some(api_error_response(
                    &ApiError::bad_request("A numeric Steam app id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let action = {
                let a = str_field(payload, "action");
                if a.is_empty() { "install" } else { a }
            };
            if action != "install" && action != "repair" {
                return Some(api_error_response(
                    &ApiError::bad_request("Steam action must be install or repair."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let verb = if action == "repair" {
                "validate"
            } else {
                "install"
            };
            if let Err(err) = open_path(&format!("steam://{verb}/{app_id}")) {
                return Some(api_error_response(
                    &ApiError::bad_request(format!("Steam did not open: {err}")),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"app_id": app_id, "action": action}),
                ctx.instance,
            ))
        }
        "/api/v2/gameyfin/test" => {
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state
                .get("settings")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let settings = match gameyfin_test_settings(&settings, payload) {
                Ok(merged) => merged,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            match test_gameyfin_connection(&settings) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(e) => Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/gameyfin/install" => {
            let raw_id = {
                let a = str_field(payload, "gameyfin_id").trim();
                if !a.is_empty() {
                    a.to_owned()
                } else {
                    match payload.get("id") {
                        Some(Value::String(s)) => s.trim().to_owned(),
                        Some(Value::Number(n)) => n.to_string(),
                        _ => String::new(),
                    }
                }
            };
            if raw_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("gameyfin_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let gid = match validate_gameyfin_id(&raw_id) {
                Ok(g) => g,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let library_id = payload.get("library_id").cloned();
            let job_key = format!("gameyfin:{gid}");
            if !ctx
                .app
                .begin_install(&job_key, json!({"state": "installing", "gameyfin_id": gid}))
            {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"state": "installing", "gameyfin_id": gid}),
                    ctx.instance,
                ));
            }
            let app = Arc::clone(&ctx.app);
            let gid_c = gid.clone();
            let jkey_c = job_key.clone();
            let job = match ctx.app.jobs.submit(
                &job_key,
                true,
                Some("gameyfin_install"),
                None,
                move |_jctx| {
                    let settings = app
                        .load_state()
                        .ok()
                        .and_then(|s| s.get("settings").and_then(Value::as_object).cloned())
                        .unwrap_or_default();
                    let res = match install_gameyfin_game(&settings, &gid_c) {
                        Ok(installed) => {
                            let inst_c = installed.clone();
                            let gid_m = gid_c.clone();
                            let lib_m = library_id.clone();
                            let _ = app.transact_state(move |st| {
                                if let Some(games) =
                                    st.get_mut("games").and_then(Value::as_array_mut)
                                {
                                    let mut found_idx = games.iter().position(|g| {
                                        g.get("gameyfin_id").and_then(Value::as_str)
                                            == Some(gid_m.as_str())
                                    });
                                    if found_idx.is_none()
                                        && let Some(ref lid) = lib_m
                                    {
                                        if let Some(n) = lid.as_u64().map(|u| u as usize)
                                            && n < games.len()
                                        {
                                            found_idx = Some(n);
                                        } else if let Some(s) = lid.as_str() {
                                            found_idx = games.iter().position(|g| {
                                                g.get("game_id").and_then(Value::as_str) == Some(s)
                                            });
                                        }
                                    }
                                    if let Some(idx) = found_idx
                                        && let Some(target) = games[idx].as_object_mut()
                                    {
                                        for (k, v) in inst_c {
                                            target.insert(k, v);
                                        }
                                    } else {
                                        games.push(Value::Object(inst_c));
                                    }
                                }
                                Ok(())
                            });
                            json!({"state": "done", "gameyfin_id": gid_c, "game": Value::Object(installed)})
                        }
                        Err(err) => {
                            json!({"state": "error", "gameyfin_id": gid_c, "error": err})
                        }
                    };
                    app.finish_install(&jkey_c, res.clone());
                    Ok(res)
                },
            ) {
                Ok(j) => j,
                Err(e) => {
                    // Release the claimed slot: leaving it at `installing` made every
                    // later retry answer 200 `installing` without ever running (RH-98).
                    ctx.app.cancel_install(&job_key);
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "installing", "gameyfin_id": gid, "job_id": job["job_id"]}),
                ctx.instance,
            ))
        }
        "/api/v2/gameyfin/uninstall" => {
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, original)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let mut target = original.as_object().cloned().unwrap_or_default();
            if target
                .get("gameyfin_id")
                .and_then(Value::as_str)
                .is_none_or(str::is_empty)
            {
                return Some(api_error_response(
                    &ApiError::bad_request("This game is not a Gameyfin entry."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let settings = state
                .get("settings")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let conf = gameyfin_settings(&settings);
            let install_root = default_install_root(&conf);
            let result = match uninstall_gameyfin_game(&mut target, &install_root) {
                Ok(r) => r,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let gid = target
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let target_c = target.clone();
            if let Err(e) = ctx.app.transact_state(move |st| {
                let mut lookup = Map::new();
                lookup.insert("game_id".into(), Value::String(gid));
                if let Ok(idx) = find_game_index_in_state(st, &lookup)
                    && let Some(g) = st
                        .get_mut("games")
                        .and_then(Value::as_array_mut)
                        .and_then(|a| a.get_mut(idx))
                        .and_then(Value::as_object_mut)
                {
                    for (k, v) in target_c {
                        g.insert(k, v);
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            Some(json_response(StatusCode::OK, &result, ctx.instance))
        }
        "/api/v2/highscores/export" => {
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, game)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let name = game
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("game")
                .to_lowercase();
            let slug = HS_SLUG_RE.replace_all(&name, "-");
            let slug = slug.trim_matches('-');
            let folder_name = if slug.is_empty() { "game" } else { slug };
            let export_dir = ctx.app.data_dir.join("highscores").join(folder_name);
            match export_highscores(&game, &export_dir, None) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(e) => Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/highscores/import" => {
            let import_dir = str_field(payload, "path").trim();
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let Some((_, game)) = game_from_payload(&state, payload) else {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            match import_highscores(&game, Path::new(import_dir), None) {
                Ok(restored) => Some(json_response(
                    StatusCode::OK,
                    &json!({"restored": restored}),
                    ctx.instance,
                )),
                Err(e) => {
                    let err = if e.contains("No high score files") {
                        ApiError::not_found(e)
                    } else {
                        ApiError::bad_request(e)
                    };
                    Some(api_error_response(&err, ctx.request_id, ctx.instance))
                }
            }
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
    use serde_json::{Map, Value, json};
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    const STORED_PASSWORD: &str = "stored-secret";

    fn stored_settings() -> Map<String, Value> {
        json!({
            "gameyfin_url": "https://gameyfin.local",
            "gameyfin_username": "testuser",
            "gameyfin_password": STORED_PASSWORD,
        })
        .as_object()
        .cloned()
        .unwrap()
    }

    #[test]
    fn gameyfin_test_keeps_stored_password_for_saved_target() {
        let payload = json!({
            "gameyfin_url": "https://gameyfin.local/",
            "gameyfin_username": "testuser",
            "gameyfin_password": "",
        });
        let merged =
            super::gameyfin_test_settings(&stored_settings(), payload.as_object().unwrap())
                .expect("saved target may reuse the stored password");
        assert_eq!(merged["gameyfin_password"], json!(STORED_PASSWORD));
        assert_eq!(merged["gameyfin_url"], json!("https://gameyfin.local/"));
    }

    #[test]
    fn gameyfin_test_refuses_to_forward_stored_password_to_another_origin() {
        let payload = json!({"gameyfin_url": "https://attacker.example"});
        let err = super::gameyfin_test_settings(&stored_settings(), payload.as_object().unwrap())
            .expect_err("a new origin requires its own password");
        assert_eq!(err.status, 400);
        assert_eq!(err.code, "GAMEYFIN_PASSWORD_REQUIRED");
        assert!(!err.message.contains(STORED_PASSWORD));
        assert!(err.message.contains("Re-enter the Gameyfin password"));
    }

    #[test]
    fn gameyfin_test_origin_match_stays_on_the_saved_server() {
        let stored = stored_settings();
        for allowed in [
            "https://gameyfin.local",
            "https://gameyfin.local/",
            "https://GAMEYFIN.local:443",
            "gameyfin.local",
        ] {
            let payload = json!({ "gameyfin_url": allowed });
            assert!(
                super::gameyfin_test_settings(&stored, payload.as_object().unwrap()).is_ok(),
                "{allowed} is the saved server"
            );
        }
        for blocked in [
            "https://gameyfin.local:8443",
            "http://gameyfin.local",
            "https://attacker.example",
            "https://gameyfin.local@attacker.example",
        ] {
            let payload = json!({ "gameyfin_url": blocked });
            let err = super::gameyfin_test_settings(&stored, payload.as_object().unwrap())
                .expect_err(blocked);
            assert_eq!(err.code, "GAMEYFIN_PASSWORD_REQUIRED", "{blocked}");
        }
    }

    #[test]
    fn gameyfin_test_refuses_to_forward_stored_password_to_another_account() {
        let payload = json!({
            "gameyfin_url": "https://gameyfin.local",
            "gameyfin_username": "someone-else",
        });
        let err = super::gameyfin_test_settings(&stored_settings(), payload.as_object().unwrap())
            .expect_err("a new account requires its own password");
        assert_eq!(err.code, "GAMEYFIN_PASSWORD_REQUIRED");
    }

    #[test]
    fn gameyfin_test_accepts_a_supplied_password_for_another_origin() {
        let payload = json!({
            "gameyfin_url": "https://other.example",
            "gameyfin_password": "typed-now",
        });
        let merged =
            super::gameyfin_test_settings(&stored_settings(), payload.as_object().unwrap())
                .expect("a supplied password needs no stored credentials");
        assert_eq!(merged["gameyfin_password"], json!("typed-now"));
        assert_eq!(merged["gameyfin_url"], json!("https://other.example"));
    }

    #[test]
    fn gameyfin_test_allows_any_target_without_a_stored_password() {
        let stored = json!({"gameyfin_url": "https://gameyfin.local"});
        let payload = json!({"gameyfin_url": "https://other.example"});
        let merged = super::gameyfin_test_settings(
            stored.as_object().unwrap(),
            payload.as_object().unwrap(),
        )
        .expect("nothing stored to protect");
        assert!(merged.get("gameyfin_password").is_none());
    }

    #[tokio::test]
    async fn gameyfin_test_route_rejects_a_new_origin_without_a_password() {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some("gameyfin-token".to_owned()),
        );
        let mut state = default_state();
        state["settings"]["gameyfin_url"] = json!("https://gameyfin.local");
        state["settings"]["gameyfin_username"] = json!("testuser");
        state["settings"]["gameyfin_password"] = json!(STORED_PASSWORD);
        app.store.save(&state).unwrap();
        let router = build_router(HttpState::new(Arc::clone(&app), None));

        let request = Request::builder()
            .method(Method::POST)
            .uri("/api/v2/gameyfin/test")
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", "gameyfin-token")
            .header("Content-Type", "application/json")
            .body(Body::from(
                serde_json::to_vec(&json!({"gameyfin_url": "https://attacker.example"})).unwrap(),
            ))
            .unwrap();
        let resp = router.oneshot(request).await.unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(body["code"], json!("GAMEYFIN_PASSWORD_REQUIRED"));
        assert!(!body.to_string().contains(STORED_PASSWORD));
    }

    fn save_path_app(dir: &tempfile::TempDir, game: Value) -> Arc<AppState> {
        let app = AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some("save-path-token".to_owned()),
        );
        let mut state = default_state();
        state["games"] = json!([game]);
        state["settings"] = json!({"save_management_enabled": true});
        app.store.save(&state).unwrap();
        app
    }

    async fn post_saves_add(app: Arc<AppState>, payload: Value) -> (StatusCode, Value) {
        let request = Request::builder()
            .method(Method::POST)
            .uri("/api/v2/saves/add")
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", "save-path-token")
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

    /// RH-20: a blank path used to resolve to `.` — the server's own CWD — and get
    /// persisted into `save_paths`.
    #[tokio::test]
    async fn saves_add_rejects_blank_relative_and_symlinked_paths() {
        let dir = tempfile::tempdir().unwrap();
        let app = save_path_app(
            &dir,
            json!({"game_id": "game-1", "name": "Doom", "path": "/games/doom.wad"}),
        );

        for path in ["", "   ", "saves/doom.sav"] {
            let (status, body) =
                post_saves_add(Arc::clone(&app), json!({"game_id": "game-1", "path": path})).await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{path:?} => {body}");
        }

        // The persisted library is untouched by the rejected calls.
        assert!(
            app.load_state_view().unwrap()["games"][0]
                .get("save_paths")
                .is_none()
        );

        let target = dir.path().join("doom.sav");
        std::fs::write(&target, b"save").unwrap();
        let (status, body) = post_saves_add(
            Arc::clone(&app),
            json!({"game_id": "game-1", "path": target.to_string_lossy()}),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        assert_eq!(
            app.load_state_view().unwrap()["games"][0]["save_paths"],
            json!([target.to_string_lossy()])
        );
    }
}
