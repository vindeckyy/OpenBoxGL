//! Game Night party queue & decks handlers (`handlers/party.py`).

use std::sync::LazyLock;

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_discovery::party::{
    PARTY_QUEUE_LIMIT, build_party_queue, clean_party_settings, delete_deck, empty_queue_reason,
    list_decks, queue_exclusion_breakdown, save_deck,
};
use openbox_discovery::query::{filter_games_by_query, parse_query};
use regex::Regex;
use serde_json::{Map, Value, json};
use uuid::Uuid;

use openbox_runtime::MediaProbeService;

use crate::handlers::shared::{RequestCtx, transact_rejectable};
use crate::middleware::{api_error_response, json_response, state_error_response};

static SEED_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[0-9a-f]{8}$").unwrap());

/// Tag library rows with the `path_exists`/`store_installed` pair the queue filters on.
///
/// `build_party_queue` and `queue_exclusion_breakdown` drop a game whose files are
/// known to be missing, but raw library rows carry no probe flag: the key was
/// always absent, the rules treat "unknown" as usable, and uninstalled games
/// stayed in every queue. Mirrors the public projection in `handlers::projection`
/// (and `handlers/party.py::_queue_games`).
fn annotate_path_flags(probe: &MediaProbeService, games: &mut [Value]) {
    let mut targets: Vec<String> = Vec::new();
    for game in games.iter() {
        let Some(obj) = game.as_object() else {
            continue;
        };
        if obj.get("path_exists").is_none()
            && let Some(path) = obj.get("path").and_then(Value::as_str)
            && !path.is_empty()
        {
            targets.push(path.to_owned());
        }
        if obj.get("store_installed").is_none() {
            let steam = obj
                .get("steam_app_id")
                .and_then(Value::as_str)
                .unwrap_or("");
            let install_dir = obj.get("install_dir").and_then(Value::as_str).unwrap_or("");
            if !steam.is_empty() && !install_dir.is_empty() {
                targets.push(install_dir.to_owned());
            }
        }
    }
    let probed = if targets.is_empty() {
        std::collections::HashMap::new()
    } else {
        probe.probe_paths_batch(&targets, false)
    };
    let is_true = |value: Option<&Value>| value.and_then(Value::as_bool).unwrap_or(false);
    for game in games.iter_mut() {
        let Some(obj) = game.as_object_mut() else {
            continue;
        };
        let (path_exists, store_installed) = {
            let path = obj.get("path").and_then(Value::as_str).unwrap_or("");
            let path_exists = match obj.get("path_exists") {
                Some(val) => is_true(Some(val)),
                None => !path.is_empty() && probed.get(path).copied().unwrap_or(false),
            };
            let store_installed = match obj.get("store_installed") {
                Some(val) => is_true(Some(val)),
                None => {
                    let steam = obj
                        .get("steam_app_id")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let install_dir = obj.get("install_dir").and_then(Value::as_str).unwrap_or("");
                    if !steam.is_empty() && !install_dir.is_empty() {
                        path_exists && probed.get(install_dir).copied().unwrap_or(false)
                    } else {
                        path_exists
                    }
                }
            };
            (path_exists, store_installed)
        };
        obj.insert("path_exists".into(), Value::Bool(path_exists));
        obj.insert("store_installed".into(), Value::Bool(store_installed));
    }
}

fn parse_int_val(val: Option<&Value>, default: i64, err_msg: &str) -> Result<i64, ApiError> {
    match val {
        None | Some(Value::Null) => Ok(default),
        Some(Value::Number(n)) => n.as_i64().ok_or_else(|| ApiError::bad_request(err_msg)),
        Some(Value::String(s)) => s
            .trim()
            .parse::<i64>()
            .map_err(|_| ApiError::bad_request(err_msg)),
        _ => Err(ApiError::bad_request(err_msg)),
    }
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/party/queue" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
            let (queue, _players, index) = clean_party_settings(&settings);
            let idx = if queue.is_empty() { 0 } else { index };
            Some(json_response(
                StatusCode::OK,
                &json!({"queue": queue, "index": idx}),
                ctx.instance,
            ))
        }
        "/api/v2/party/decks" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            Some(json_response(
                StatusCode::OK,
                &json!({"decks": list_decks(&state)}),
                ctx.instance,
            ))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/party/queue" => {
            let players =
                match parse_int_val(payload.get("players"), 2, "players must be an integer") {
                    Ok(p) if (2..=8).contains(&p) => p,
                    Ok(_) => {
                        return Some(api_error_response(
                            &ApiError::bad_request("players must be between 2 and 8"),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                    Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
                };
            let minutes =
                match parse_int_val(payload.get("minutes"), 0, "minutes must be an integer") {
                    Ok(m) if m >= 0 => m,
                    Ok(_) => {
                        return Some(api_error_response(
                            &ApiError::bad_request("minutes must be >= 0"),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                    Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
                };
            let query = match payload.get("query") {
                None | Some(Value::Null) => String::new(),
                Some(Value::String(s)) => s.trim().to_owned(),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("query must be text")
                            .with_code("PARTY_QUERY_INVALID"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if query.chars().count() > 500 {
                return Some(api_error_response(
                    &ApiError::bad_request("query must be at most 500 characters")
                        .with_code("PARTY_QUERY_INVALID"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }

            let seed = match payload.get("seed") {
                None | Some(Value::Null) => Uuid::new_v4().simple().to_string()[..8].to_owned(),
                Some(Value::String(s)) if s.is_empty() => {
                    Uuid::new_v4().simple().to_string()[..8].to_owned()
                }
                Some(Value::String(s)) if SEED_RE.is_match(s) => s.clone(),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("seed must be 8 lowercase hex characters")
                            .with_code("PARTY_SEED_INVALID"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let seed_num = u64::from_str_radix(&seed, 16).unwrap_or(0);

            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut games: Vec<Value> = state
                .get("games")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter(|g| g.is_object()).cloned().collect())
                .unwrap_or_default();
            annotate_path_flags(&ctx.app.media_probe, &mut games);
            if !query.is_empty() {
                let parsed = parse_query(&query, None);
                games = filter_games_by_query(&games, &parsed, None);
            }
            let queue =
                build_party_queue(&games, players, minutes, PARTY_QUEUE_LIMIT, Some(seed_num));
            let queue_for_save = queue.clone();
            if let Err(e) = ctx.app.transact_state(|live| {
                if let Some(root) = live.as_object_mut() {
                    let settings = root
                        .entry("settings".to_owned())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if let Some(sm) = settings.as_object_mut() {
                        sm.insert("party_queue".into(), json!(queue_for_save));
                        sm.insert("party_players".into(), json!(players));
                        sm.insert("party_index".into(), json!(0));
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            let breakdown = queue_exclusion_breakdown(&games, players, minutes);
            let empty_reason = if queue.is_empty() {
                Value::String(empty_queue_reason(&breakdown, players))
            } else {
                Value::Null
            };
            let count = queue.len();
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "queue": queue,
                    "count": count,
                    "seed": seed,
                    "query": query,
                    "matched": games.len(),
                    "empty_reason": empty_reason,
                    "excluded": breakdown,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/party/next" => {
            // An empty queue is a rejection, not a commit: advancing to nothing used to
            // still invalidate every cache and rebuild the read model (RH-175).
            let outcome = match transact_rejectable(&ctx.app, |live| {
                let settings_val = live.get("settings").cloned().unwrap_or_else(|| json!({}));
                let (queue, _players, mut idx) = clean_party_settings(&settings_val);
                if queue.is_empty() {
                    return Err(ApiError::bad_request(
                        "party queue is empty — build one first",
                    ));
                }
                idx = (idx + 1) % queue.len();
                if let Some(root) = live.as_object_mut() {
                    let settings = root
                        .entry("settings".to_owned())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if let Some(sm) = settings.as_object_mut() {
                        sm.insert("party_index".into(), json!(idx));
                    }
                }
                let game_id = queue[idx].clone();
                let mut name = game_id.clone();
                if let Some(games) = live.get("games").and_then(Value::as_array) {
                    for g in games {
                        if g.get("game_id").and_then(Value::as_str) == Some(game_id.as_str())
                            || g.get("id")
                                .map(|v| {
                                    v.as_str()
                                        .map(str::to_owned)
                                        .unwrap_or_else(|| v.to_string())
                                })
                                .as_deref()
                                == Some(game_id.as_str())
                        {
                            if let Some(n) = g
                                .get("name")
                                .and_then(Value::as_str)
                                .filter(|s| !s.is_empty())
                            {
                                name = n.to_owned();
                            }
                            break;
                        }
                    }
                }
                Ok((game_id, name, idx))
            }) {
                Ok((_, res)) => res,
                Err(rejection) => return Some(rejection.response(ctx)),
            };
            let (game_id, name, index) = outcome;
            Some(json_response(
                StatusCode::OK,
                &json!({"game_id": game_id, "name": name, "index": index}),
                ctx.instance,
            ))
        }
        "/api/v2/party/decks" => {
            let name = payload.get("name").cloned();
            let query = payload.get("query").cloned();
            let players = payload.get("players").cloned();
            let minutes = payload.get("minutes").cloned();
            // `save_deck` can mutate `party_decks` before rejecting on the deck cap, so
            // a rejection must abort rather than commit that partial write (RH-175).
            match transact_rejectable(&ctx.app, |cur| {
                save_deck(
                    cur,
                    name.as_ref(),
                    query.as_ref(),
                    players.as_ref(),
                    minutes.as_ref(),
                )
                .map_err(|msg| ApiError::bad_request(msg).with_code("PARTY_DECK_INVALID"))
            }) {
                Ok((_, deck)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "deck": deck}),
                    ctx.instance,
                )),
                Err(rejection) => Some(rejection.response(ctx)),
            }
        }
        "/api/v2/party/decks/delete" => {
            let name = payload
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("")
                .to_owned();
            if name.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("name is required").with_code("PARTY_DECK_INVALID"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let name_for_mut = name.clone();
            match transact_rejectable(&ctx.app, |cur| {
                if delete_deck(cur, &name_for_mut) {
                    Ok(())
                } else {
                    Err(ApiError::not_found("Deck not found.").with_code("PARTY_DECK_NOT_FOUND"))
                }
            }) {
                Ok((_, ())) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "deleted": name}),
                    ctx.instance,
                )),
                Err(rejection) => Some(rejection.response(ctx)),
            }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_game_with_a_missing_path_is_marked_unusable() {
        // PC-125: without the probe flags the queue rules treat a missing path
        // as "unknown, therefore usable" and keep uninstalled games.
        let dir = tempfile::tempdir().unwrap();
        let present = dir.path().join("present.sfc");
        std::fs::write(&present, b"rom").unwrap();
        let probe = MediaProbeService::new(dir.path());
        let mut games = vec![
            json!({"game_id": "gone", "path": dir.path().join("gone.sfc").to_string_lossy()}),
            json!({"game_id": "here", "path": present.to_string_lossy()}),
            json!({"game_id": "store", "path": "", "store_installed": true}),
        ];
        annotate_path_flags(&probe, &mut games);
        assert_eq!(games[0]["path_exists"], json!(false));
        assert_eq!(games[0]["store_installed"], json!(false));
        assert_eq!(games[1]["path_exists"], json!(true));
        assert_eq!(games[1]["store_installed"], json!(true));
        assert_eq!(games[2]["path_exists"], json!(false));
        assert_eq!(games[2]["store_installed"], json!(true));
    }

    #[test]
    fn a_steam_row_probes_its_install_dir() {
        let dir = tempfile::tempdir().unwrap();
        let missing_dir = dir.path().join("library/steam/440");
        let probe = MediaProbeService::new(dir.path());
        let mut games = vec![json!({
            "game_id": "steam",
            "path": missing_dir.to_string_lossy(),
            "steam_app_id": "440",
            "install_dir": missing_dir.to_string_lossy(),
        })];
        annotate_path_flags(&probe, &mut games);
        assert_eq!(games[0]["path_exists"], json!(false));
        assert_eq!(games[0]["store_installed"], json!(false));
    }
}
