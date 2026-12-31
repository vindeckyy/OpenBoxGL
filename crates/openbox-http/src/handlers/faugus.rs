//! Faugus Launcher status, scan, and import HTTP handlers. Mirrors `handlers/faugus.py`.

use axum::http::StatusCode;
use axum::response::Response;
use openbox_emulators::faugus;
use openbox_imports::state_imports::merge_imported_games;
use serde_json::{Map, Value, json};

use crate::handlers::shared::RequestCtx;
use crate::middleware::{api_error_response, json_response};

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/faugus/status" => {
            let dirs = faugus::find_faugus_data_dirs();
            Some(json_response(
                StatusCode::OK,
                &json!({"installed": !dirs.is_empty(), "data_dirs": dirs}),
                ctx.instance,
            ))
        }
        "/api/v2/faugus/scan" => {
            let games = faugus::scan_faugus_games(None);
            let count = games.len();
            Some(json_response(
                StatusCode::OK,
                &json!({"games": games, "count": count}),
                ctx.instance,
            ))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, _payload: &Map<String, Value>) -> Option<Response> {
    if ctx.path != "/api/v2/faugus/import" {
        return None;
    }
    let candidates = faugus::scan_faugus_games(None);
    let found = candidates.len();
    let incoming: Vec<Value> = candidates
        .into_iter()
        .map(|cand| {
            let path = cand["path"].as_str().unwrap_or("");
            let launch = if path.is_empty() {
                ""
            } else {
                "umu-run {path}"
            };
            json!({
                "name": cand["name"],
                "platform": "PC",
                "path": path,
                "source": "Faugus",
                "faugus_id": cand["faugus_id"],
                "launch": launch,
                "wine_prefix": cand["prefix"],
                "source_identity": cand["source_identity"],
            })
        })
        .collect();
    let incoming_names: Vec<String> = incoming
        .iter()
        .filter_map(|g| g.get("name").and_then(Value::as_str).map(str::to_owned))
        .collect();
    match merge_imported_games(&ctx.app, incoming, |g| {
        let fid = match g.get("faugus_id") {
            Some(Value::String(s)) => s.trim().to_owned(),
            Some(Value::Number(n)) => n.to_string(),
            _ => String::new(),
        };
        vec!["faugus".into(), fid]
    }) {
        Ok((added, found_merged)) => {
            ctx.app.media_probe.clear_caches();
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "added": added,
                    "found": found_merged.max(found),
                    "imported": incoming_names.into_iter().take(added).collect::<Vec<_>>(),
                    "count": added,
                }),
                ctx.instance,
            ))
        }
        Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
    }
}
