//! Metadata search, status, sync, apply, match, IGDB, match-preview, auto-scrape,
//! scrape-settings, and achievements refresh/override handlers (`handlers/metadata.py`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_core::machines::{MACHINES, job_result_state_for};
use openbox_metadata::http::{download_bytes_sync, ext_from_url};
use openbox_metadata::igdb::{
    apply_to_game as apply_igdb_metadata, fetch_game as fetch_igdb_game,
    is_configured as igdb_configured, search_games as search_igdb_games,
};
use openbox_metadata::lbdb::{
    DEFAULT_MATCH_ITEMS_LIMIT, MATCH_COMMIT_BATCH_SIZE, MAX_MATCH_ITEMS_LIMIT, MAX_REJECTED_IDS,
    MatchPreviewJobOptions, apply_game_metadata, apply_match_decisions, apply_preview_fields,
    batch_match, commit_staged_auto_matches, create_match_preview_record, lbdb_media_candidates,
    list_match_preview_items, load_match_preview, load_metadata_record, match_preview_document,
    run_match_preview_job_batched, save_match_preview, search_games, sync_database,
};
use openbox_metadata::media::update_steam_metadata;
use openbox_metadata::providers::{APPLY_FIELDS, apply_candidate, search_all};
use openbox_metadata::screenscraper::{
    HASH_TIER_DUAL, apply_to_game as apply_ss_metadata, confident_hash_match,
    is_configured as ss_configured, system_id_for_platform,
};
use openbox_metadata::steam_achievements::{get_achievements, load_steam_credentials};
use openbox_metadata::steamgrid::{
    choose_media as choose_sgdb_media, clean_media_url as clean_sgdb_url,
    game_info as sgdb_game_info, is_configured as sgdb_configured,
    search_games as search_sgdb_games,
};
use openbox_runtime::AppState;
use openbox_runtime::media_probe::MEDIA_TYPES_ALL;
use parking_lot::Mutex;
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::handlers::projection::{
    find_game_index_in_state as find_game_index, find_game_index_in_state_strict,
};
use crate::handlers::shared::{RequestCtx, bool_field, parse_limit, str_field, with_game_mut};
use crate::middleware::{api_error_response, json_response, state_error_response};

static METADATA_JOB: LazyLock<Mutex<Map<String, Value>>> = LazyLock::new(|| Mutex::new(Map::new()));
static MATCH_JOB: LazyLock<Mutex<Map<String, Value>>> = LazyLock::new(|| Mutex::new(Map::new()));
static EXACT_MEDIA_URL_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^https?://\S+$").unwrap());
static NON_ALNUM_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^a-z0-9]").unwrap());

const AUTO_SCRAPE_SS_BUDGET: usize = 50;
const AUTO_SCRAPE_IGDB_BUDGET: usize = 50;
const AUTO_SCRAPE_SGDB_BUDGET: usize = 50;
const AUTO_SCRAPE_SGDB_KINDS: &[&str] = &["cover", "background", "clear_logo", "icon", "banner"];
const AUTO_SCRAPE_DEFAULT_MEDIA: &[&str] = &["cover", "background", "screenshots"];

const SCRAPE_SETTING_KEYS: &[(&str, bool)] = &[
    ("scrape_after_import", true),
    ("scrape_screenscraper_enabled", false),
    ("scrape_igdb_enabled", false),
    ("scrape_steamgrid_enabled", false),
];

pub fn metadata_db_path(app: &AppState) -> PathBuf {
    app.data_dir.join("metadata").join("launchbox.db")
}

fn game_from_query<'a>(ctx: &RequestCtx<'_>, state: &'a Value) -> Result<&'a Value, ApiError> {
    let mut payload = Map::new();
    if let Some(gid) = ctx.query_first("game_id").filter(|s| !s.is_empty()) {
        payload.insert("game_id".into(), Value::String(gid));
    }
    if let Some(id_val) = ctx
        .query_first("id")
        .or_else(|| ctx.query_first("index"))
        .filter(|s| !s.is_empty())
    {
        payload.insert("id".into(), Value::String(id_val));
    }
    let idx = find_game_index(state, &payload)?;
    state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|arr| arr.get(idx))
        .ok_or_else(|| ApiError::game_not_found("Game not found."))
}

fn preview_state_for_job(ctx: &RequestCtx<'_>, job_id: Option<&str>) -> String {
    let Some(jid) = job_id.filter(|s| !s.is_empty()) else {
        return "ready".to_owned();
    };
    let Some(op) = ctx.app.operations.get(jid) else {
        return "ready".to_owned();
    };
    job_result_state_for(
        op.get("state").and_then(Value::as_str),
        &MACHINES["match_preview"].states,
    )
    .to_owned()
}

fn scrape_settings_obj(state: &Value) -> Value {
    let settings = state.get("settings").and_then(Value::as_object);
    let mut out = Map::new();
    for &(k, default) in SCRAPE_SETTING_KEYS {
        let v = settings
            .and_then(|s| s.get(k))
            .and_then(Value::as_bool)
            .unwrap_or(default);
        out.insert(k.to_owned(), Value::Bool(v));
    }
    Value::Object(out)
}

fn clean_exact_media_urls(
    value: Option<&Value>,
    allowed: &HashSet<(String, String)>,
) -> HashMap<String, String> {
    let mut out = HashMap::new();
    if let Some(obj) = value.and_then(Value::as_object) {
        for (k, v) in obj {
            let kind = k.trim();
            let url = v.as_str().unwrap_or("").trim();
            if MEDIA_TYPES_ALL.contains(&kind)
                && EXACT_MEDIA_URL_RE.is_match(url)
                && allowed.contains(&(kind.to_owned(), url.to_owned()))
            {
                out.insert(kind.to_owned(), url.to_owned());
            }
        }
    }
    out
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/metadata/status" => {
            let job = Value::Object(METADATA_JOB.lock().clone());
            let match_job = Value::Object(MATCH_JOB.lock().clone());
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let games = state
                .get("games")
                .and_then(Value::as_array)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let total = games.len();
            let matched = games
                .iter()
                .filter(|g| {
                    g.get("launchbox_db_id")
                        .is_some_and(|v| !v.is_null() && v.as_str() != Some(""))
                })
                .count();
            let ratio = if total > 0 {
                ((matched as f64 / total as f64) * 10000.0).round_ties_even() / 10000.0
            } else {
                0.0
            };
            let mut coverage = Map::new();
            coverage.insert("games".into(), json!(total));
            coverage.insert("matched_games".into(), json!(matched));
            coverage.insert("matched_ratio".into(), json!(ratio));
            let mut sorted_types: Vec<&str> = MEDIA_TYPES_ALL.to_vec();
            sorted_types.sort_unstable();
            // Coverage counts a game when one of its stored paths is an
            // *approved* media path that still exists. Two bugs hid behind the
            // old `as_str().is_file()` probe: `screenshots` is an array on every
            // game, so `as_str()` never matched and `with_screenshots` was
            // permanently 0, and a raw path outside the media roots counted as
            // coverage. Sanitize once, then read every path through the shared
            // file-probe cache instead of stat-ing the library on each poll.
            let mut raw_values: Vec<String> = Vec::new();
            for field in &sorted_types {
                for game in games {
                    match game.get(*field) {
                        Some(Value::Array(items)) => {
                            for item in items {
                                if let Some(text) = item.as_str() {
                                    raw_values.push(text.to_owned());
                                }
                            }
                        }
                        Some(Value::String(text)) => raw_values.push(text.clone()),
                        _ => {}
                    }
                }
            }
            let sanitized: Vec<String> = raw_values
                .iter()
                .map(|value| ctx.app.media_probe.sanitize_media_path(value))
                .collect();
            let probed = ctx.app.media_probe.probe_paths_batch(&sanitized, true);
            let covered = |game: &Value, field: &str| -> bool {
                let mut values: Vec<&str> = Vec::new();
                match game.get(field) {
                    Some(Value::Array(items)) => {
                        values.extend(items.iter().filter_map(Value::as_str));
                    }
                    Some(Value::String(text)) => values.push(text.as_str()),
                    _ => {}
                }
                values.iter().any(|value| {
                    let safe = ctx.app.media_probe.sanitize_media_path(value);
                    !safe.is_empty() && probed.get(&safe).copied().unwrap_or(false)
                })
            };
            for field in sorted_types {
                let with_cnt = games.iter().filter(|g| covered(g, field)).count();
                coverage.insert(format!("with_{field}"), json!(with_cnt));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "ready": metadata_db_path(&ctx.app).is_file(),
                    "job": job,
                    "match_job": match_job,
                    "coverage": coverage,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/search" => {
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::conflict("Download the LaunchBox metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let game = match game_from_query(ctx, &state) {
                Ok(g) => g,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            // `?q=` parses to an empty value, but Python's `parse_qs` drops blank
            // parameters (`keep_blank_values=False`), so a blank `q` falls back to
            // the game's own name instead of searching for nothing (RH-119).
            let title = ctx
                .query_first("q")
                .filter(|q| !q.is_empty())
                .unwrap_or_else(|| {
                    game.get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned()
                });
            let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
            let results = match search_games(&db_path, &title, platform, 20) {
                Ok(r) => r,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let mut query_game = game.clone();
            if let Some(m) = query_game.as_object_mut() {
                m.insert("name".into(), Value::String(title));
            }
            let candidates = search_all(&state, &db_path, &query_game, None, 20);
            Some(json_response(
                StatusCode::OK,
                &json!({"results": results, "candidates": candidates}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/igdb/search" => {
            let query = ctx.query_first("q").unwrap_or_default();
            let platform = ctx.query_first("platform").unwrap_or_default();
            match search_igdb_games(&query, &platform, 12) {
                Ok(results) => Some(json_response(
                    StatusCode::OK,
                    &json!({"results": results}),
                    ctx.instance,
                )),
                Err(e) => Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/metadata/matches/preview" => {
            let pid = ctx.query_first("preview_id").unwrap_or_default();
            let pid = pid.trim();
            if pid.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("preview_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let preview = match load_match_preview(&ctx.app.data_dir, pid, false) {
                Ok(p) => p,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut doc = match_preview_document(&preview);
            let mut st = preview_state_for_job(ctx, preview.get("job_id").and_then(Value::as_str));
            match preview.get("state").and_then(Value::as_str) {
                Some("ready") => st = "ready".to_owned(),
                Some("cancelled") => st = "cancelled".to_owned(),
                _ => {}
            }
            doc["state"] = Value::String(st);
            Some(json_response(StatusCode::OK, &doc, ctx.instance))
        }
        "/api/v2/metadata/matches/items" => {
            let pid = ctx.query_first("preview_id").unwrap_or_default();
            let pid = pid.trim();
            if pid.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("preview_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let cursor = ctx.query_first("cursor");
            let limit = match parse_limit(
                ctx.query_first("limit").as_deref(),
                DEFAULT_MATCH_ITEMS_LIMIT,
                MAX_MATCH_ITEMS_LIMIT,
            ) {
                Ok(n) => n,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let match_class = ctx.query_first("class").filter(|s| !s.is_empty());
            if let Some(ref mc) = match_class
                && !matches!(
                    mc.as_str(),
                    "exact_review" | "likely" | "possible" | "unmatched"
                )
            {
                return Some(api_error_response(
                    &ApiError::bad_request("Invalid class filter."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let undecided_only = ctx.query_first("undecided").is_some_and(|v| {
                matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes")
            });
            match list_match_preview_items(
                &ctx.app.data_dir,
                pid,
                cursor.as_deref(),
                limit,
                match_class.as_deref(),
                undecided_only,
            ) {
                Ok(payload) => Some(json_response(StatusCode::OK, &payload, ctx.instance)),
                Err(e) => Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/metadata/media-candidates" => {
            let db_id = ctx
                .query_first("database_id")
                .and_then(|s| s.trim().parse::<i64>().ok())
                .unwrap_or(0);
            if db_id <= 0 {
                return Some(api_error_response(
                    &ApiError::bad_request("database_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::conflict("Download the metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            match lbdb_media_candidates(&db_path, db_id) {
                Ok(candidates) => Some(json_response(
                    StatusCode::OK,
                    &json!({"database_id": db_id, "candidates": candidates}),
                    ctx.instance,
                )),
                Err(e) => Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/metadata/scrape-settings" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            Some(json_response(
                StatusCode::OK,
                &scrape_settings_obj(&state),
                ctx.instance,
            ))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/metadata/steam" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let idx = match find_game_index_in_state_strict(&state, payload) {
                Ok(i) => i,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut target = state["games"][idx].as_object().cloned().unwrap_or_default();
            let gid = target
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            if let Err(e) = update_steam_metadata(&mut target, &ctx.app.data_dir) {
                return Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let found = match ctx.app.transact_state(|st| {
                Ok(with_game_mut(st, &gid, |m| {
                    for (k, v) in &target {
                        m.insert(k.clone(), v.clone());
                    }
                }))
            }) {
                Ok((_, found)) => found,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !found {
                // The game was deleted between the read and the commit; the write did
                // not happen, so a 200 would claim it did (RH-118).
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            ctx.app.bump_media_epoch();
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/sync" => {
            {
                let mut job = METADATA_JOB.lock();
                if job.get("state").and_then(Value::as_str) == Some("downloading") {
                    let cur = Value::Object(job.clone());
                    return Some(json_response(StatusCode::OK, &cur, ctx.instance));
                }
                job.clear();
                job.insert("state".into(), Value::String("downloading".to_owned()));
            }
            let db_path = metadata_db_path(&ctx.app);
            let job = match ctx
                .app
                .jobs
                .submit("metadata", false, None, None, move |_ctx| {
                    let res = sync_database(&db_path, |phase, cur, tot| {
                        let mut job = METADATA_JOB.lock();
                        job.insert("phase".into(), Value::String(phase.to_owned()));
                        job.insert("bytes".into(), json!(cur));
                        job.insert("total".into(), json!(tot));
                    });
                    let mut job = METADATA_JOB.lock();
                    job.clear();
                    match res {
                        Ok(()) => {
                            job.insert("state".into(), Value::String("done".to_owned()));
                            job.insert("phase".into(), Value::String("done".to_owned()));
                            Ok(json!({"state": "done"}))
                        }
                        Err(err) => {
                            job.insert("state".into(), Value::String("error".to_owned()));
                            job.insert("error".into(), Value::String(err.clone()));
                            Err(err)
                        }
                    }
                }) {
                Ok(j) => j,
                Err(err) => {
                    let mut job = METADATA_JOB.lock();
                    job.clear();
                    job.insert("state".into(), Value::String("error".to_owned()));
                    job.insert("error".into(), Value::String(err.clone()));
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(err),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "downloading", "job_id": job.get("job_id")}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/match" => {
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::conflict("Download the metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let platform = payload
                .get("platform")
                .and_then(Value::as_str)
                .unwrap_or("all")
                .to_owned();
            {
                let mut job = MATCH_JOB.lock();
                if job.get("state").and_then(Value::as_str) == Some("running") {
                    let cur = Value::Object(job.clone());
                    return Some(json_response(StatusCode::OK, &cur, ctx.instance));
                }
                job.clear();
                job.insert("state".into(), Value::String("running".to_owned()));
                job.insert("matched".into(), json!(0));
                job.insert("scanned".into(), json!(0));
                job.insert("errors".into(), json!([]));
            }
            let app = Arc::clone(&ctx.app);
            let submitted = ctx
                .app
                .jobs
                .submit("metadata-match", false, None, None, move |_ctx| {
                    // RH-32: reset MATCH_JOB if load_state fails or the worker panics.
                    struct MatchJobGuard {
                        armed: bool,
                    }
                    impl Drop for MatchJobGuard {
                        fn drop(&mut self) {
                            if self.armed {
                                let mut job = MATCH_JOB.lock();
                                if job.get("state").and_then(Value::as_str) == Some("running") {
                                    job.insert("state".into(), Value::String("error".to_owned()));
                                }
                            }
                        }
                    }
                    let mut guard = MatchJobGuard { armed: true };
                    let state = app.load_state().map_err(|e| e.to_string())?;
                    let candidates: Vec<&Value> = state
                        .get("games")
                        .and_then(Value::as_array)
                        .map(|arr| {
                            arr.iter()
                                .filter(|g| {
                                    let no_id = g
                                        .get("launchbox_db_id")
                                        .is_none_or(|v| v.is_null() || v.as_str() == Some(""));
                                    let plat_ok = platform == "all"
                                        || g.get("platform").and_then(Value::as_str)
                                            == Some(platform.as_str());
                                    let has_name = g
                                        .get("name")
                                        .and_then(Value::as_str)
                                        .is_some_and(|s| !s.trim().is_empty());
                                    no_id && plat_ok && has_name
                                })
                                .collect()
                        })
                        .unwrap_or_default();
                    let scanned = candidates.len();
                    if scanned == 0 {
                        let mut job = MATCH_JOB.lock();
                        job.insert("state".into(), Value::String("done".to_owned()));
                        job.insert("scanned".into(), json!(0));
                        job.insert("matched".into(), json!(0));
                        return Ok(json!({"scanned": 0, "matched": 0}));
                    }
                    let titles: Vec<(String, String)> = candidates
                        .iter()
                        .map(|g| {
                            (
                                g["name"].as_str().unwrap_or("").trim().to_owned(),
                                g.get("platform")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .to_owned(),
                            )
                        })
                        .collect();
                    let matches = match batch_match(&db_path, &titles) {
                        Ok(m) => m,
                        Err(e) => {
                            let mut job = MATCH_JOB.lock();
                            job.insert("state".into(), Value::String("error".to_owned()));
                            job.insert("error".into(), Value::String(e.clone()));
                            return Err(e);
                        }
                    };
                    let mut matched_records: HashMap<String, String> = HashMap::new();
                    for g in &candidates {
                        let gid = g.get("game_id").and_then(Value::as_str).unwrap_or("");
                        let key = (
                            g["name"].as_str().unwrap_or("").trim().to_owned(),
                            g.get("platform")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_owned(),
                        );
                        if let Some(rec) = matches.get(&key) {
                            matched_records.insert(gid.to_owned(), rec["database_id"].to_string());
                        }
                    }
                    let mut matched_count = 0usize;
                    let mut errors: Vec<String> = Vec::new();
                    if !matched_records.is_empty()
                        && let Err(e) = app.transact_state(|st| {
                            if let Some(games) = st.get_mut("games").and_then(Value::as_array_mut) {
                                for g in games.iter_mut() {
                                    if let Some(gid) = g.get("game_id").and_then(Value::as_str)
                                        && let Some(db_id) = matched_records.get(gid)
                                    {
                                        g["launchbox_db_id"] = Value::String(db_id.clone());
                                        matched_count += 1;
                                    }
                                }
                            }
                            Ok(())
                        })
                    {
                        errors.push(format!("Batch state update error: {e}"));
                    }
                    let mut job = MATCH_JOB.lock();
                    job.insert("state".into(), Value::String("done".to_owned()));
                    job.insert("scanned".into(), json!(scanned));
                    job.insert("matched".into(), json!(matched_count));
                    job.insert(
                        "errors".into(),
                        json!(
                            errors
                                .iter()
                                .rev()
                                .take(20)
                                .rev()
                                .cloned()
                                .collect::<Vec<_>>()
                        ),
                    );
                    guard.armed = false;
                    Ok(json!({"scanned": scanned, "matched": matched_count}))
                });
            if let Err(err) = submitted {
                let mut job = MATCH_JOB.lock();
                job.insert("state".into(), Value::String("error".to_owned()));
                job.insert("error".into(), Value::String(err.clone()));
                drop(job);
                return Some(api_error_response(
                    &ApiError::job_state_conflict(err),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({"state": "running"}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/apply" => {
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request("Download the metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let empty_arr = Vec::new();
            let Some(media_arr) = payload
                .get("media")
                .map(|v| v.as_array())
                .unwrap_or(Some(&empty_arr))
            else {
                return Some(api_error_response(
                    &ApiError::bad_request("Invalid media selection."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let mut media_types: Vec<String> = Vec::new();
            for m in media_arr {
                let s = m.as_str().unwrap_or("");
                if !MEDIA_TYPES_ALL.contains(&s) {
                    return Some(api_error_response(
                        &ApiError::bad_request("Invalid media selection."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                media_types.push(s.to_owned());
            }
            let Some(db_id) = payload.get("database_id").and_then(|v| match v {
                Value::Number(n) => n.as_i64(),
                Value::String(s) => s.trim().parse::<i64>().ok(),
                _ => None,
            }) else {
                return Some(api_error_response(
                    &ApiError::bad_request("database_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let overwrite = bool_field(payload, "overwrite");
            let allowed_urls: HashSet<(String, String)> = lbdb_media_candidates(&db_path, db_id)
                .unwrap_or_default()
                .into_iter()
                .filter_map(|e| {
                    Some((
                        e.get("kind")?.as_str()?.to_owned(),
                        e.get("url")?.as_str()?.to_owned(),
                    ))
                })
                .collect();
            let exact_urls = clean_exact_media_urls(payload.get("media_urls"), &allowed_urls);
            media_types.retain(|k| !exact_urls.contains_key(k));

            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let idx = match find_game_index(&state, payload) {
                Ok(i) => i,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let original = state["games"][idx].as_object().cloned().unwrap_or_default();
            if media_types.iter().any(|k| k == "manual")
                && original
                    .get("path")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .is_none_or(str::is_empty)
            {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "This game has no file path, so no manual can be imported.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let gid = original
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let reg_pri: Option<Vec<String>> = state
                .get("settings")
                .and_then(|s| s.get("region_priority"))
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(Value::as_str)
                        .map(ToOwned::to_owned)
                        .collect()
                });
            let mut updated = original.clone();
            let lb_media_root = ctx.app.data_dir.join("media").join("launchbox");
            if let Err(e) = apply_game_metadata(
                &mut updated,
                &db_path,
                db_id,
                &media_types,
                &lb_media_root,
                overwrite,
                reg_pri.as_deref(),
            ) {
                return Some(api_error_response(
                    &ApiError::bad_request(e),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !exact_urls.is_empty() {
                let item_root = lb_media_root.join(db_id.to_string());
                for (kind, url) in &exact_urls {
                    if !overwrite
                        && original.get(kind).is_some_and(|v| match v {
                            Value::String(s) => !s.is_empty(),
                            Value::Array(a) => !a.is_empty(),
                            _ => false,
                        })
                    {
                        continue;
                    }
                    let dest = item_root.join(format!("{kind}{}", ext_from_url(url, ".jpg")));
                    if let Ok(path) = download_bytes_sync(url, &dest) {
                        if kind == "screenshots" {
                            updated.insert(kind.clone(), json!([path]));
                        } else {
                            updated.insert(kind.clone(), Value::String(path));
                        }
                    }
                }
            }
            let notes: Vec<Value> = updated
                .remove("_media_notes")
                .and_then(|v| v.as_array().cloned())
                .unwrap_or_default();
            let mut changes = BTreeMap::new();
            for (k, v) in &updated {
                if original.get(k) != Some(v) {
                    changes.insert(k.clone(), v.clone());
                }
            }
            let updated_keys: Vec<String> = changes.keys().cloned().collect();
            let found = match ctx.app.transact_state(|st| {
                Ok(with_game_mut(st, &gid, |m| {
                    for (k, v) in &changes {
                        m.insert(k.clone(), v.clone());
                    }
                }))
            }) {
                Ok((_, found)) => found,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !found {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            ctx.app.bump_media_epoch();
            Some(json_response(
                StatusCode::OK,
                &json!({"updated": updated_keys, "notes": notes}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/igdb/apply" => {
            let Some(igdb_id) = payload.get("igdb_id").and_then(|v| match v {
                Value::Number(n) => n.as_i64(),
                Value::String(s) => s.trim().parse::<i64>().ok(),
                _ => None,
            }) else {
                return Some(api_error_response(
                    &ApiError::bad_request("igdb_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let idx = match find_game_index(&state, payload) {
                Ok(i) => i,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let gid = state["games"][idx]
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let metadata = match fetch_igdb_game(igdb_id) {
                Ok(m) => m,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let (found, game_name) = match ctx.app.transact_state(|st| {
                let mut game_name = String::new();
                let found = with_game_mut(st, &gid, |m| {
                    apply_igdb_metadata(m, &metadata);
                    game_name = m
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned();
                });
                Ok((found, game_name))
            }) {
                Ok((_, out)) => out,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !found {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"applied": true, "game": game_name}),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/candidates/apply" => {
            let Some(candidate) = payload.get("candidate").filter(|v| v.is_object()) else {
                return Some(api_error_response(
                    &ApiError::bad_request("candidate must be an object"),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let overwrite = bool_field(payload, "overwrite");
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let idx = match find_game_index(&state, payload) {
                Ok(i) => i,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let mut target = state["games"][idx].as_object().cloned().unwrap_or_default();
            let gid = target
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let plugin_id = candidate
                .get("plugin_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_owned();
            if plugin_id.is_empty() {
                if let Err(e) = apply_candidate(&mut target, candidate, overwrite, None) {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            } else {
                // Plugin candidates go through the plugin hook so media stays
                // queued and the manifest/grant are re-checked (PP-19).
                let candidate_id = candidate.get("id").and_then(Value::as_str).unwrap_or("");
                let plugins_dir = ctx.app.data_dir.join("plugins");
                let queue_path = ctx.app.data_dir.join("media-queue.json");
                let db_path = metadata_db_path(&ctx.app);
                if let Err(e) = openbox_plugins::providers::plugin_metadata_apply(
                    &plugins_dir,
                    &plugin_id,
                    &mut target,
                    candidate_id,
                    overwrite,
                    &queue_path,
                    None,
                    Some(&state),
                    Some(&db_path),
                    Some(&ctx.app.root_dir),
                ) {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            }
            let found = match ctx.app.transact_state(|st| {
                Ok(with_game_mut(st, &gid, |m| {
                    for key in APPLY_FIELDS {
                        if let Some(v) = target.get(*key) {
                            let empty = v.is_null()
                                || v.as_str() == Some("")
                                || v.as_array().is_some_and(Vec::is_empty);
                            if !empty {
                                let cur_empty = m
                                    .get(*key)
                                    .map(|x| {
                                        x.is_null()
                                            || x.as_str() == Some("")
                                            || x.as_array().is_some_and(Vec::is_empty)
                                    })
                                    .unwrap_or(true);
                                if overwrite || cur_empty {
                                    m.insert((*key).to_owned(), v.clone());
                                }
                            }
                        }
                    }
                    if let Some(prov) = target
                        .get("metadata_provider")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                        && (overwrite
                            || m.get("metadata_provider")
                                .and_then(Value::as_str)
                                .is_none_or(str::is_empty))
                    {
                        m.insert("metadata_provider".into(), Value::String(prov.to_owned()));
                    }
                }))
            }) {
                Ok((_, found)) => found,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            if !found {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true, "game_id": gid}),
                ctx.instance,
            ))
        }
        "/api/v2/achievements/refresh" => {
            let game_id = str_field(payload, "game_id");
            let source = str_field(payload, "source");
            if game_id.is_empty() || source.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("game_id and source are required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if source == "retroachievements" {
                return Some(api_error_response(
                    &ApiError::bad_request("Use the RetroAchievements route to match a ROM."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let idx = match find_game_index(&state, payload) {
                Ok(i) => i,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let game = &state["games"][idx];
            if source == "steam" {
                let app_id = game
                    .get("steam_app_id")
                    .map(|v| match v {
                        Value::String(s) => s.trim().to_owned(),
                        Value::Number(n) => n.to_string(),
                        _ => String::new(),
                    })
                    .unwrap_or_default();
                if app_id.is_empty() {
                    return Some(api_error_response(
                        &ApiError::bad_request("This game has no Steam app id."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let creds = load_steam_credentials(&ctx.app.data_dir);
                if creds.api_key.is_empty() || creds.steam_id.is_empty() {
                    return Some(api_error_response(
                        &ApiError::bad_request("Configure the Steam API key and Steam ID first."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Err(e) = get_achievements(
                    &ctx.app.data_dir,
                    &app_id,
                    &creds.steam_id,
                    &creds.api_key,
                    false,
                ) {
                    return Some(api_error_response(
                        &ApiError::bad_request(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            } else if source.starts_with("plugin:") {
                let parts: Vec<&str> = source.splitn(3, ':').collect();
                if parts.len() != 3 || parts[1].is_empty() || parts[2].is_empty() {
                    return Some(api_error_response(
                        &ApiError::bad_request(
                            "Plugin achievement sources must be plugin:<id>:<source>.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let plugins_dir = ctx.app.data_dir.join("plugins");
                let hook_payload = json!({
                    "action": "achievements",
                    "source": parts[2],
                    "game": game,
                });
                let db_path = metadata_db_path(&ctx.app);
                let (result, err) = openbox_plugins::host::run_plugin_hook(
                    &plugins_dir,
                    parts[1],
                    "stats",
                    &hook_payload,
                    Some(20),
                    Some(&state),
                    db_path.is_file().then_some(db_path.as_path()),
                    Some(&ctx.app.root_dir),
                );
                if !err.is_empty() {
                    return Some(api_error_response(
                        &ApiError::bad_request(err),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some(res_obj) = result
                    && let Some(achievements) =
                        res_obj.get("achievements").and_then(Value::as_array)
                {
                    let gid_s = game
                        .get("game_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned();
                    let ach_val = Value::Array(achievements.clone());
                    let src_key = source.to_owned();
                    if !gid_s.is_empty()
                        && let Err(e) = ctx.app.transact_state(|st| {
                            if let Some(games) = st.get_mut("games").and_then(Value::as_array_mut)
                                && let Some(t) = games.iter_mut().find(|g| {
                                    g.get("game_id").and_then(Value::as_str) == Some(&gid_s)
                                })
                                && let Some(m) = t.as_object_mut()
                            {
                                let entry = m
                                    .entry("plugin_achievements".to_owned())
                                    .or_insert_with(|| Value::Object(Map::new()));
                                if let Some(map) = entry.as_object_mut() {
                                    map.insert(src_key.to_owned(), ach_val);
                                }
                            }
                            Ok(())
                        })
                    {
                        return Some(state_error_response(&e, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                return Some(api_error_response(
                    &ApiError::bad_request("Unknown achievement source."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            ctx.app.invalidate_caches();
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true, "game_id": game_id, "source": source}),
                ctx.instance,
            ))
        }
        "/api/v2/achievements/override" => {
            let game_id = str_field(payload, "game_id").to_owned();
            let source = str_field(payload, "source").to_owned();
            if game_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("game_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !matches!(source.as_str(), "retroachievements" | "steam" | "gog")
                && !source.starts_with("plugin:")
            {
                return Some(api_error_response(
                    &ApiError::bad_request("Unknown achievement source."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if bool_field(payload, "clear") {
                if let Err(e) = ctx.app.transact_state(|st| {
                    if let Some(ov) = st
                        .get_mut("achievement_overrides")
                        .and_then(Value::as_object_mut)
                        && let Some(pg) = ov.get_mut(&game_id).and_then(Value::as_object_mut)
                    {
                        pg.remove(&source);
                        if pg.is_empty() {
                            ov.remove(&game_id);
                        }
                    }
                    Ok(())
                }) {
                    return Some(state_error_response(&e, ctx.request_id, ctx.instance));
                }
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "cleared": true}),
                    ctx.instance,
                ));
            }
            let parse_int = |k: &str| match payload.get(k) {
                None | Some(Value::Null) => Ok(0i64),
                Some(Value::Number(n)) => n.as_i64().ok_or(()),
                Some(Value::String(s)) => s.trim().parse::<i64>().map_err(|_| ()),
                _ => Err(()),
            };
            let (Ok(earned), Ok(total)) = (parse_int("earned"), parse_int("total")) else {
                return Some(api_error_response(
                    &ApiError::bad_request("earned and total must be whole numbers."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            if earned < 0 || total < 0 || earned > total || total > 10000 {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "Achievement totals must satisfy 0 <= earned <= total <= 10000.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let mastered = payload
                .get("mastered")
                .and_then(Value::as_bool)
                .unwrap_or(total > 0 && earned >= total);
            let mut not_found = false;
            let tx = ctx.app.transact_state(|st| {
                let mut probe = Map::new();
                probe.insert("game_id".into(), Value::String(game_id.clone()));
                if find_game_index(st, &probe).is_err() {
                    not_found = true;
                    return Err(openbox_store::StateError::Corrupt("not found".into()));
                }
                let Some(root) = st.as_object_mut() else {
                    return Ok(());
                };
                let ov = root
                    .entry("achievement_overrides".to_owned())
                    .or_insert_with(|| Value::Object(Map::new()));
                if !ov.is_object() {
                    *ov = Value::Object(Map::new());
                }
                if let Some(ov_map) = ov.as_object_mut() {
                    let pg = ov_map
                        .entry(game_id.clone())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if !pg.is_object() {
                        *pg = Value::Object(Map::new());
                    }
                    if let Some(pg_map) = pg.as_object_mut() {
                        pg_map.insert(
                            source.clone(),
                            json!({
                                "earned": earned,
                                "total": total,
                                "mastered": mastered,
                                "manual": true,
                            }),
                        );
                    }
                }
                Ok(())
            });
            if not_found {
                return Some(api_error_response(
                    &ApiError::game_not_found("Game not found."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if let Err(e) = tx {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "source": source,
                    "earned": earned,
                    "total": total,
                    "mastered": mastered,
                    "manual": true,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/matches/preview" => {
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::conflict("Download the metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let scope: Option<String> = match payload.get("scope") {
                None | Some(Value::Null) => None,
                Some(Value::String(s)) => {
                    let trimmed = s.trim();
                    if trimmed != "library" {
                        return Some(api_error_response(
                            &ApiError::bad_request("scope must be 'library'."),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                    Some(trimmed.to_owned())
                }
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("scope must be 'library'."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let game_ids: Option<Vec<String>> = match payload.get("game_ids") {
                None | Some(Value::Null) => None,
                Some(Value::Array(a)) => Some(
                    a.iter()
                        .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                        .collect(),
                ),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("game_ids must be an array or null."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let batch_id = str_field(payload, "import_batch_id");
            let resolved_library_ids: Option<Vec<String>> = if scope.as_deref() == Some("library") {
                if game_ids.is_some() || !batch_id.is_empty() {
                    return Some(api_error_response(
                        &ApiError::bad_request(
                            "scope='library' is mutually exclusive with game_ids and import_batch_id.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let state_view = match ctx.app.load_state_view() {
                    Ok(s) => s,
                    Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
                };
                let mut seen = HashSet::new();
                let ids: Vec<String> = state_view
                    .get("games")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|g| {
                                g.get("game_id")
                                    .and_then(Value::as_str)
                                    .map(str::trim)
                                    .filter(|s| !s.is_empty())
                                    .map(ToOwned::to_owned)
                            })
                            .filter(|id| seen.insert(id.clone()))
                            .collect()
                    })
                    .unwrap_or_default();
                Some(ids)
            } else {
                None
            };
            let target_count = resolved_library_ids
                .as_ref()
                .map(Vec::len)
                .or_else(|| game_ids.as_ref().map(Vec::len));
            let preview = match create_match_preview_record(
                &ctx.app.data_dir,
                game_ids,
                if batch_id.is_empty() {
                    None
                } else {
                    Some(batch_id)
                },
                scope.as_deref(),
                target_count,
            ) {
                Ok(p) => p,
                Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let pid = preview["preview_id"].as_str().unwrap_or("").to_owned();
            let app = Arc::clone(&ctx.app);
            let pid_c = pid.clone();
            let target = json!({"preview_id": pid, "scope": scope, "target_count": target_count});
            // Gate the background worker until job_id is persisted to preview.json so
            // the HTTP thread and worker never concurrently overwrite each other's file.
            struct NotifyOnDrop(Arc<(std::sync::Mutex<bool>, std::sync::Condvar)>);
            impl Drop for NotifyOnDrop {
                fn drop(&mut self) {
                    let (lock, cvar) = &*self.0;
                    let mut ready = lock.lock().unwrap_or_else(|e| e.into_inner());
                    *ready = true;
                    cvar.notify_all();
                }
            }
            let job_id_gate = Arc::new((std::sync::Mutex::new(false), std::sync::Condvar::new()));
            let worker_gate = Arc::clone(&job_id_gate);
            let release_worker = NotifyOnDrop(Arc::clone(&job_id_gate));
            let job = match ctx.app.jobs.submit(
                &format!("metadata-match-preview:{pid}"),
                true,
                Some("metadata.match_preview"),
                Some(&target),
                move |jctx| {
                    {
                        let (lock, cvar) = &*worker_gate;
                        let mut ready = lock.lock().unwrap_or_else(|e| e.into_inner());
                        while !*ready {
                            ready = cvar.wait(ready).unwrap_or_else(|e| e.into_inner());
                        }
                    }
                    let st = app.load_state_view().map_err(|e| e.to_string())?;
                    run_match_preview_job_batched(
                        &app.data_dir,
                        &db_path,
                        &pid_c,
                        &st,
                        MatchPreviewJobOptions {
                            resolved_game_ids: resolved_library_ids.as_deref(),
                            cancel: Some(jctx.cancel_flag()),
                            batch_size: MATCH_COMMIT_BATCH_SIZE,
                        },
                        |batch| {
                            let (_, committed) = app
                                .transact_state(|cur| Ok(commit_staged_auto_matches(cur, batch)))
                                .map_err(|e| e.to_string())?;
                            Ok(committed)
                        },
                    )
                    .map_err(|e| e.message)
                },
            ) {
                Ok(j) => j,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let job_id = job
                .get("job_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            if let Ok(mut reloaded) = load_match_preview(&ctx.app.data_dir, &pid, true) {
                reloaded["job_id"] = Value::String(job_id.clone());
                let _ = save_match_preview(&ctx.app.data_dir, &reloaded);
            }
            drop(release_worker);
            let st = preview_state_for_job(ctx, Some(&job_id));
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({
                    "preview_id": pid,
                    "revision": preview["revision"],
                    "job_id": job_id,
                    "state": st,
                    "scope": scope,
                    "target_count": target_count.unwrap_or(0),
                }),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/matches/decisions" => {
            let pid = str_field(payload, "preview_id");
            if pid.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("preview_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let expected_revision = match payload.get("revision") {
                None | Some(Value::Null) => None,
                Some(Value::Number(n)) if n.as_i64().is_some() => n.as_i64(),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("revision must be an integer."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let Some(items) = payload
                .get("items")
                .and_then(Value::as_array)
                .filter(|a| !a.is_empty())
            else {
                return Some(api_error_response(
                    &ApiError::bad_request("items must be a non-empty array."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let (mut result, rejections) =
                match apply_match_decisions(&ctx.app.data_dir, pid, items, expected_revision) {
                    Ok(pair) => pair,
                    Err(e) => return Some(api_error_response(&e, ctx.request_id, ctx.instance)),
                };
            if !rejections.is_empty() {
                // `never` decisions are a promise the user made; a frozen or
                // unwritable library must surface as an error rather than a 200 that
                // quietly forgot them (RH-117).
                if let Err(e) = ctx.app.transact_state(|st| {
                    if let Some(games) = st.get_mut("games").and_then(Value::as_array_mut) {
                        for (gid, db_id) in &rejections {
                            if let Some(g) = games.iter_mut().find(|x| {
                                x.get("game_id").and_then(Value::as_str) == Some(gid.as_str())
                            }) && let Some(gm) = g.as_object_mut()
                            {
                                let mut existing: Vec<String> = gm
                                    .get("rejected_launchbox_ids")
                                    .and_then(Value::as_array)
                                    .map(|a| {
                                        a.iter()
                                            .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                                            .collect()
                                    })
                                    .unwrap_or_default();
                                if !existing.contains(db_id) {
                                    existing.push(db_id.clone());
                                }
                                if existing.len() > MAX_REJECTED_IDS {
                                    let drop_n = existing.len() - MAX_REJECTED_IDS;
                                    existing.drain(..drop_n);
                                }
                                gm.insert(
                                    "rejected_launchbox_ids".into(),
                                    Value::Array(existing.into_iter().map(Value::String).collect()),
                                );
                            }
                        }
                    }
                    Ok(())
                }) {
                    return Some(state_error_response(&e, ctx.request_id, ctx.instance));
                }
            }
            if let Some(m) = result.as_object_mut() {
                m.insert("preview_id".into(), Value::String(pid.to_owned()));
            }
            Some(json_response(StatusCode::OK, &result, ctx.instance))
        }
        "/api/v2/metadata/matches/apply" => {
            let db_path = metadata_db_path(&ctx.app);
            if !db_path.is_file() {
                return Some(api_error_response(
                    &ApiError::conflict("Download the metadata database first."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let pid = str_field(payload, "preview_id").to_owned();
            if pid.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("preview_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let Some(revision) = payload.get("revision").and_then(Value::as_i64) else {
                return Some(api_error_response(
                    &ApiError::bad_request("revision is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            let game_ids: Option<HashSet<String>> = match payload.get("game_ids") {
                None | Some(Value::Null) => None,
                Some(Value::Array(a)) => Some(
                    a.iter()
                        .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                        .collect(),
                ),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("game_ids must be an array or null."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let field_allow_list: Option<Vec<String>> = payload
                .get("field_allow_list")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                        .collect()
                });
            let media_allow = payload
                .get("media_allow_list")
                .and_then(Value::as_array)
                .is_some_and(|a| !a.is_empty());
            if media_allow {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "media_allow_list is not supported in metadata apply; use /api/media/bulk.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let replace_existing = bool_field(payload, "replace_existing");
            if replace_existing
                && field_allow_list.as_ref().is_none_or(Vec::is_empty)
                && !media_allow
            {
                return Some(api_error_response(
                    &ApiError::bad_request("replace_existing requires a non-empty allow-list."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if let Err(e) = load_match_preview(&ctx.app.data_dir, &pid, false) {
                return Some(api_error_response(&e, ctx.request_id, ctx.instance));
            }
            let backup_path = if replace_existing {
                let state = match ctx.app.load_state() {
                    Ok(s) => s,
                    Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
                };
                let keep = state
                    .get("settings")
                    .and_then(|s| s.get("backup_auto_keep"))
                    .and_then(Value::as_u64)
                    .map(|v| v.clamp(1, 50) as usize)
                    .unwrap_or(5);
                match openbox_sync::backup::create_backup(
                    &ctx.app.data_dir,
                    &state,
                    None,
                    keep,
                    false,
                    2,
                ) {
                    Ok(p) => Some(p.to_string_lossy().into_owned()),
                    Err(err) => {
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                }
            } else {
                None
            };
            let app = Arc::clone(&ctx.app);
            let pid_c = pid.clone();
            let target = json!({"preview_id": pid, "revision": revision, "backup": backup_path});
            let job = match ctx.app.jobs.submit(
                &format!("metadata-match-apply:{pid}"),
                true,
                Some("metadata.apply"),
                Some(&target),
                move |jctx| {
                    let preview =
                        load_match_preview(&app.data_dir, &pid_c, false).map_err(|e| e.message)?;
                    if preview.get("revision").and_then(Value::as_i64).unwrap_or(0) != revision {
                        return Err("Preview revision is stale.".to_owned());
                    }
                    let decisions = preview
                        .get("decisions")
                        .and_then(Value::as_object)
                        .cloned()
                        .unwrap_or_default();
                    let mut pending_records: Vec<(String, String, Value)> = Vec::new();
                    let flush_apply_batch =
                        |batch: &mut Vec<(String, String, Value)>| -> Result<(), String> {
                            if batch.is_empty() {
                                return Ok(());
                            }
                            let allow_c = field_allow_list.clone();
                            let batch_items = std::mem::take(batch);
                            app.transact_state(|st| {
                                if let Some(games) =
                                    st.get_mut("games").and_then(Value::as_array_mut)
                                {
                                    let mut by_id: HashMap<String, usize> =
                                        HashMap::with_capacity(games.len());
                                    for (i, g) in games.iter().enumerate() {
                                        if let Some(id) = g.get("game_id").and_then(Value::as_str) {
                                            by_id.entry(id.to_owned()).or_insert(i);
                                        }
                                    }
                                    for (gid_c, db_id_owned, record) in &batch_items {
                                        if let Some(&idx) = by_id.get(gid_c)
                                            && let Some(gm) = games[idx].as_object_mut()
                                        {
                                            let _ = apply_preview_fields(
                                                gm,
                                                record,
                                                db_id_owned,
                                                allow_c.as_deref(),
                                                replace_existing,
                                            );
                                        }
                                    }
                                }
                                Ok(())
                            })
                            .map_err(|e| e.to_string())?;
                            Ok(())
                        };
                    for (gid, dec) in decisions {
                        if jctx.is_cancelled() {
                            break;
                        }
                        if let Some(ref w) = game_ids
                            && !w.contains(&gid)
                        {
                            continue;
                        }
                        let act = dec.get("action").and_then(Value::as_str).unwrap_or("");
                        let Some(db_id_s) = dec
                            .get("database_id")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                        else {
                            continue;
                        };
                        if !matches!(act, "accept" | "choose") {
                            continue;
                        }
                        let Ok(db_id) = db_id_s.parse::<i64>() else {
                            continue;
                        };
                        let record = load_metadata_record(&db_path, db_id)?;
                        pending_records.push((gid.clone(), db_id_s.to_owned(), record));
                        if pending_records.len() >= MATCH_COMMIT_BATCH_SIZE {
                            flush_apply_batch(&mut pending_records)?;
                        }
                    }
                    if !jctx.is_cancelled() {
                        flush_apply_batch(&mut pending_records)?;
                    }
                    Ok(preview)
                },
            ) {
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
                &json!({
                    "job_id": job.get("job_id").cloned().unwrap_or(Value::Null),
                    "preview_id": pid,
                    "revision": revision,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/auto-scrape" => {
            let batch = str_field(payload, "import_batch_id").to_owned();
            if batch.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("import_batch_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let scrape_cfg = scrape_settings_obj(&state);
            if !scrape_cfg["scrape_after_import"].as_bool().unwrap_or(true) {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({"queued": false, "reason": "scrape_after_import is disabled"}),
                    ctx.instance,
                ));
            }
            // A supplied `media_types` must be a list of media type names, exactly as
            // Python's `queue_auto_scrape` requires: `None` means "use the settings",
            // while anything else is coerced like Python's `str(kind)` and then
            // validated, so `{"media_types": "cover"}` is a 400 instead of the
            // defaults silently coming back (RH-119).
            let media_types: Vec<String> = match payload.get("media_types") {
                None | Some(Value::Null) => state
                    .get("settings")
                    .and_then(|s| s.get("auto_import_media_types"))
                    .and_then(Value::as_array)
                    .map(|a| {
                        a.iter()
                            .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                            .collect()
                    })
                    .filter(|v: &Vec<String>| !v.is_empty())
                    .unwrap_or_else(|| {
                        AUTO_SCRAPE_DEFAULT_MEDIA
                            .iter()
                            .map(|s| (*s).to_owned())
                            .collect()
                    }),
                Some(Value::Array(items)) => {
                    let mut out = Vec::with_capacity(items.len());
                    for item in items {
                        match item {
                            Value::String(s) => out.push(s.clone()),
                            Value::Number(n) => out.push(n.to_string()),
                            _ => {
                                return Some(api_error_response(
                                    &ApiError::bad_request("Invalid media type selection."),
                                    ctx.request_id,
                                    ctx.instance,
                                ));
                            }
                        }
                    }
                    out
                }
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("Invalid media type selection."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if !media_types
                .iter()
                .all(|m| MEDIA_TYPES_ALL.contains(&m.as_str()))
            {
                return Some(api_error_response(
                    &ApiError::bad_request("Invalid media type selection."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let overwrite = bool_field(payload, "overwrite");
            let db_path = metadata_db_path(&ctx.app);
            let preview_id = if db_path.is_file() {
                create_match_preview_record(&ctx.app.data_dir, None, Some(&batch), None, None)
                    .ok()
                    .and_then(|p| p["preview_id"].as_str().map(ToOwned::to_owned))
            } else {
                None
            };

            let app1 = Arc::clone(&ctx.app);
            let batch1 = batch.clone();
            let pid1 = preview_id.clone();
            let db1 = db_path.clone();
            let match_target = json!({"import_batch_id": batch, "preview_id": preview_id});
            let match_job = match ctx.app.jobs.submit(
                &format!("metadata-match:{batch}"),
                true,
                Some("metadata.match_auto"),
                Some(&match_target),
                move |jctx| {
                    let mut summary = json!({"batch": batch1, "preview_id": pid1});
                    if db1.is_file()
                        && let Some(ref pid) = pid1
                    {
                        if let Ok(st) = app1.load_state_view()
                            && let Ok(prev) = run_match_preview_job_batched(
                                &app1.data_dir,
                                &db1,
                                pid,
                                &st,
                                MatchPreviewJobOptions {
                                    resolved_game_ids: None,
                                    cancel: Some(jctx.cancel_flag()),
                                    batch_size: MATCH_COMMIT_BATCH_SIZE,
                                },
                                |batch_items| {
                                    let (_, committed) = app1
                                        .transact_state(|cur| {
                                            Ok(commit_staged_auto_matches(cur, batch_items))
                                        })
                                        .map_err(|e| e.to_string())?;
                                    Ok(committed)
                                },
                            )
                        {
                            summary["lbdb"] = json!({
                                "counts": prev["counts"],
                                "auto_applied": prev["auto_applied"],
                            });
                        }
                    } else {
                        summary["lbdb"] = json!({"skipped": "metadata database not downloaded"});
                    }
                    // Opt-in ScreenScraper dual-hash pass
                    let cfg = app1
                        .load_state()
                        .map(|s| scrape_settings_obj(&s))
                        .unwrap_or_else(|_| json!({}));
                    if cfg["scrape_screenscraper_enabled"]
                        .as_bool()
                        .unwrap_or(false)
                        && ss_configured()
                    {
                        let mut matched = 0usize;
                        let mut errors = Vec::new();
                        if let Ok(st) = app1.load_state() {
                            let unmatched: Vec<Value> = st
                                .get("games")
                                .and_then(Value::as_array)
                                .map(|a| {
                                    a.iter()
                                        .filter(|g| {
                                            g.get("import_batch_id").and_then(Value::as_str)
                                                == Some(batch1.as_str())
                                                && g.get("launchbox_db_id").is_none_or(|v| {
                                                    v.is_null() || v.as_str() == Some("")
                                                })
                                                && g.get("igdb_id").is_none_or(Value::is_null)
                                                && g.get("screenscraper_id")
                                                    .is_none_or(Value::is_null)
                                                && g.get("path")
                                                    .and_then(Value::as_str)
                                                    .is_some_and(|p| Path::new(p).is_file())
                                        })
                                        .take(AUTO_SCRAPE_SS_BUDGET)
                                        .cloned()
                                        .collect()
                                })
                                .unwrap_or_default();
                            for g in unmatched {
                                if jctx.is_cancelled() {
                                    break;
                                }
                                let p = g["path"].as_str().unwrap_or("");
                                let sid = system_id_for_platform(
                                    g.get("platform").and_then(Value::as_str).unwrap_or(""),
                                );
                                match confident_hash_match(
                                    Path::new(p),
                                    sid,
                                    Some(&app1.data_dir.join("cache")),
                                ) {
                                    Ok((meta, tier)) if tier == HASH_TIER_DUAL => {
                                        let gid = g["game_id"].as_str().unwrap_or("").to_owned();
                                        let flds: Vec<String> = [
                                            "name",
                                            "description",
                                            "year",
                                            "genre",
                                            "developer",
                                            "publisher",
                                        ]
                                        .iter()
                                        .map(|s| (*s).to_owned())
                                        .collect();
                                        if app1
                                            .transact_state(|cur| {
                                                if let Some(games) = cur
                                                    .get_mut("games")
                                                    .and_then(Value::as_array_mut)
                                                    && let Some(t) = games.iter_mut().find(|x| {
                                                        x.get("game_id").and_then(Value::as_str)
                                                            == Some(&gid)
                                                    })
                                                    && let Some(m) = t.as_object_mut()
                                                {
                                                    apply_ss_metadata(m, &meta, &flds);
                                                    m.insert(
                                                        "matched_by".into(),
                                                        Value::String("hash".to_owned()),
                                                    );
                                                    m.insert(
                                                        "match_confidence".into(),
                                                        Value::String(HASH_TIER_DUAL.to_owned()),
                                                    );
                                                }
                                                Ok(())
                                            })
                                            .is_ok()
                                        {
                                            matched += 1;
                                        }
                                    }
                                    Ok(_) => {}
                                    Err(e) => errors.push(e),
                                }
                            }
                        }
                        summary["screenscraper"] = json!({"matched": matched, "errors": errors});
                    } else {
                        summary["screenscraper"] = json!({"skipped": true});
                    }
                    // Opt-in IGDB exact-title pass
                    if cfg["scrape_igdb_enabled"].as_bool().unwrap_or(false) && igdb_configured() {
                        let mut matched = 0usize;
                        let mut errors = Vec::new();
                        if let Ok(st) = app1.load_state() {
                            let unmatched: Vec<Value> = st
                                .get("games")
                                .and_then(Value::as_array)
                                .map(|a| {
                                    a.iter()
                                        .filter(|g| {
                                            g.get("import_batch_id").and_then(Value::as_str)
                                                == Some(batch1.as_str())
                                                && g.get("launchbox_db_id").is_none_or(|v| {
                                                    v.is_null() || v.as_str() == Some("")
                                                })
                                                && g.get("igdb_id").is_none_or(Value::is_null)
                                                && g.get("screenscraper_id")
                                                    .is_none_or(Value::is_null)
                                        })
                                        .take(AUTO_SCRAPE_IGDB_BUDGET)
                                        .cloned()
                                        .collect()
                                })
                                .unwrap_or_default();
                            for g in unmatched {
                                if jctx.is_cancelled() {
                                    break;
                                }
                                let name =
                                    g.get("name").and_then(Value::as_str).unwrap_or("").trim();
                                if name.is_empty() {
                                    continue;
                                }
                                let plat = g.get("platform").and_then(Value::as_str).unwrap_or("");
                                let wanted = NON_ALNUM_RE
                                    .replace_all(&name.to_lowercase(), "")
                                    .into_owned();
                                match search_igdb_games(name, plat, 5) {
                                    Ok(cands) => {
                                        let game_year = g
                                            .get("year")
                                            .and_then(|v| {
                                                v.as_i64().or_else(|| {
                                                    v.as_str()
                                                        .and_then(|s| s.trim().get(..4))
                                                        .and_then(|y| y.parse::<i64>().ok())
                                                })
                                            })
                                            .filter(|y| *y >= 1950);
                                        let hit = cands.into_iter().find(|c| {
                                            let cn = c
                                                .get("name")
                                                .and_then(Value::as_str)
                                                .unwrap_or("")
                                                .to_lowercase();
                                            if NON_ALNUM_RE.replace_all(&cn, "") != wanted {
                                                return false;
                                            }
                                            if let Some(gy) = game_year {
                                                let cy = c
                                                    .get("release_year")
                                                    .or_else(|| c.get("year"))
                                                    .and_then(|v| {
                                                        v.as_i64().or_else(|| {
                                                            v.as_str()
                                                                .and_then(|s| s.trim().get(..4))
                                                                .and_then(|y| y.parse::<i64>().ok())
                                                        })
                                                    });
                                                if let Some(cy) = cy
                                                    && (cy - gy).abs() > 1
                                                {
                                                    return false;
                                                }
                                            }
                                            true
                                        });
                                        if let Some(top) = hit
                                            && let Some(id) = top.get("id").and_then(Value::as_i64)
                                            && let Ok(meta) = fetch_igdb_game(id)
                                        {
                                            let gid =
                                                g["game_id"].as_str().unwrap_or("").to_owned();
                                            if app1
                                                .transact_state(|cur| {
                                                    if let Some(games) = cur
                                                        .get_mut("games")
                                                        .and_then(Value::as_array_mut)
                                                        && let Some(t) =
                                                            games.iter_mut().find(|x| {
                                                                x.get("game_id")
                                                                    .and_then(Value::as_str)
                                                                    == Some(&gid)
                                                            })
                                                        && let Some(m) = t.as_object_mut()
                                                    {
                                                        apply_igdb_metadata(m, &meta);
                                                        m.insert(
                                                            "matched_by".into(),
                                                            Value::String("igdb".to_owned()),
                                                        );
                                                        m.insert(
                                                            "match_confidence".into(),
                                                            Value::String("exact_title".to_owned()),
                                                        );
                                                    }
                                                    Ok(())
                                                })
                                                .is_ok()
                                            {
                                                matched += 1;
                                            }
                                        }
                                    }
                                    Err(e) => errors.push(e),
                                }
                            }
                        }
                        summary["igdb"] = json!({"matched": matched, "errors": errors});
                    } else {
                        summary["igdb"] = json!({"skipped": true});
                    }
                    Ok(summary)
                },
            ) {
                Ok(j) => j,
                Err(e) => {
                    return Some(api_error_response(
                        &ApiError::job_state_conflict(e),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };

            let app2 = Arc::clone(&ctx.app);
            let batch2 = batch.clone();
            let mt2 = media_types.clone();
            let match_job_name = format!("metadata-match:{batch}");
            let media_target = json!({"import_batch_id": batch, "media_types": media_types});
            let media_job = match ctx.app.jobs.submit(
                &format!("metadata-media:{batch}"),
                true,
                Some("metadata.media_auto"),
                Some(&media_target),
                move |jctx| {
                    // RH-29: wait for the paired match job to finish writing
                    // launchbox_db_id before querying targets for media downloads.
                    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(300);
                    loop {
                        if jctx.is_cancelled() || std::time::Instant::now() >= deadline {
                            break;
                        }
                        let snap = app2.jobs.snapshot(&match_job_name);
                        let st_name = snap.get("state").and_then(Value::as_str).unwrap_or("");
                        if !matches!(st_name, "queued" | "running" | "cancelling") {
                            break;
                        }
                        std::thread::sleep(std::time::Duration::from_millis(100));
                    }
                    let mut summary = json!({"batch": batch2, "media_types": mt2});
                    let st = app2.load_state().map_err(|e| e.to_string())?;
                    let targets: Vec<Value> = st
                        .get("games")
                        .and_then(Value::as_array)
                        .map(|a| {
                            a.iter()
                                .filter(|g| {
                                    g.get("import_batch_id").and_then(Value::as_str)
                                        == Some(batch2.as_str())
                                        && g.get("launchbox_db_id")
                                            .is_some_and(|v| !v.is_null() && v.as_str() != Some(""))
                                })
                                .cloned()
                                .collect()
                        })
                        .unwrap_or_default();
                    summary["targets"] = json!(targets.len());
                    if db_path.is_file() {
                        let lb_root = app2.data_dir.join("media").join("launchbox");
                        let mut changes_by_id: HashMap<String, Map<String, Value>> = HashMap::new();
                        let mut errors = Vec::new();
                        for g in &targets {
                            if jctx.is_cancelled() {
                                break;
                            }
                            let gid = g["game_id"].as_str().unwrap_or("").to_owned();
                            let Some(db_id) = g.get("launchbox_db_id").and_then(|v| match v {
                                Value::Number(n) => n.as_i64(),
                                Value::String(s) => s.trim().parse::<i64>().ok(),
                                _ => None,
                            }) else {
                                continue;
                            };
                            let orig = g.as_object().cloned().unwrap_or_default();
                            let mut upd = orig.clone();
                            match apply_game_metadata(
                                &mut upd, &db_path, db_id, &mt2, &lb_root, overwrite, None,
                            ) {
                                Ok(()) => {
                                    upd.remove("_media_notes");
                                    let mut ch = Map::new();
                                    for (k, v) in upd {
                                        if orig.get(&k) != Some(&v) {
                                            ch.insert(k, v);
                                        }
                                    }
                                    if !ch.is_empty() {
                                        changes_by_id.insert(gid, ch);
                                    }
                                }
                                Err(e) => errors.push(e),
                            }
                        }
                        if !changes_by_id.is_empty() {
                            let _ = app2.transact_state(|cur| {
                                if let Some(games) =
                                    cur.get_mut("games").and_then(Value::as_array_mut)
                                {
                                    for g in games.iter_mut() {
                                        if let Some(gid) = g.get("game_id").and_then(Value::as_str)
                                            && let Some(ch) = changes_by_id.get(gid)
                                            && let Some(m) = g.as_object_mut()
                                        {
                                            for (k, v) in ch {
                                                m.insert(k.clone(), v.clone());
                                            }
                                        }
                                    }
                                }
                                Ok(())
                            });
                            app2.bump_media_epoch();
                        }
                        summary["lbdb"] = json!({"updated": changes_by_id.len(), "errors": errors});
                    } else {
                        summary["lbdb"] = json!({"skipped": "metadata database not downloaded"});
                    }
                    // Opt-in SteamGridDB fill
                    let cfg = scrape_settings_obj(&st);
                    if cfg["scrape_steamgrid_enabled"].as_bool().unwrap_or(false)
                        && sgdb_configured()
                    {
                        let kinds: Vec<String> = AUTO_SCRAPE_SGDB_KINDS
                            .iter()
                            .filter(|k| mt2.iter().any(|m| m == **k))
                            .map(|s| (*s).to_owned())
                            .collect();
                        let mut filled = 0usize;
                        let mut errors = Vec::new();
                        if !kinds.is_empty() {
                            let sg_targets: Vec<Value> = st
                                .get("games")
                                .and_then(Value::as_array)
                                .map(|a| {
                                    a.iter()
                                        .filter(|g| {
                                            g.get("import_batch_id").and_then(Value::as_str)
                                                == Some(batch2.as_str())
                                                && (g.get("launchbox_db_id").is_some_and(|v| {
                                                    !v.is_null() && v.as_str() != Some("")
                                                }) || g
                                                    .get("igdb_id")
                                                    .is_some_and(|v| !v.is_null())
                                                    || g.get("screenscraper_id")
                                                        .is_some_and(|v| !v.is_null()))
                                                && kinds.iter().any(|k| {
                                                    g.get(k)
                                                        .and_then(Value::as_str)
                                                        .is_none_or(str::is_empty)
                                                })
                                        })
                                        .take(AUTO_SCRAPE_SGDB_BUDGET)
                                        .cloned()
                                        .collect()
                                })
                                .unwrap_or_default();
                            let cache_dir = app2.data_dir.join("cache");
                            for g in sg_targets {
                                if jctx.is_cancelled() {
                                    break;
                                }
                                let name = g.get("name").and_then(Value::as_str).unwrap_or("");
                                let gid = g["game_id"].as_str().unwrap_or("").to_owned();
                                let missing: Vec<String> = kinds
                                    .iter()
                                    .filter(|k| {
                                        g.get(*k).and_then(Value::as_str).is_none_or(str::is_empty)
                                    })
                                    .cloned()
                                    .collect();
                                if let Ok(found) = search_sgdb_games(name, 1, Some(&cache_dir))
                                    && let Some(first) = found.first()
                                    && let Some(sgid) = first.get("id").and_then(Value::as_i64)
                                    && let Ok(meta) = sgdb_game_info(sgid, Some(&cache_dir))
                                {
                                    let urls = choose_sgdb_media(&meta, &missing);
                                    let slug: String = name
                                        .chars()
                                        .filter(|c| {
                                            c.is_alphanumeric()
                                                || *c == '-'
                                                || *c == '_'
                                                || *c == ' '
                                        })
                                        .collect::<String>()
                                        .trim()
                                        .replace(' ', "-")
                                        .chars()
                                        .take(60)
                                        .collect();
                                    let mroot = app2
                                        .data_dir
                                        .join("media")
                                        .join("steamgrid")
                                        .join(if slug.is_empty() { &gid } else { &slug });
                                    let mut downloaded = Map::new();
                                    for (k, u) in urls {
                                        let cu = clean_sgdb_url(&u);
                                        if cu.is_empty() {
                                            continue;
                                        }
                                        let dest =
                                            mroot.join(format!("{k}{}", ext_from_url(&cu, ".jpg")));
                                        if let Ok(p) = download_bytes_sync(&cu, &dest) {
                                            downloaded.insert(k, Value::String(p));
                                        }
                                    }
                                    if !downloaded.is_empty() {
                                        let dl = downloaded.clone();
                                        let gid_c = gid.clone();
                                        if app2
                                            .transact_state(|cur| {
                                                if let Some(games) = cur
                                                    .get_mut("games")
                                                    .and_then(Value::as_array_mut)
                                                    && let Some(t) = games.iter_mut().find(|x| {
                                                        x.get("game_id").and_then(Value::as_str)
                                                            == Some(&gid_c)
                                                    })
                                                    && let Some(m) = t.as_object_mut()
                                                {
                                                    for (k, v) in &dl {
                                                        m.insert(k.clone(), v.clone());
                                                    }
                                                }
                                                Ok(())
                                            })
                                            .is_ok()
                                        {
                                            filled += 1;
                                        }
                                    }
                                } else {
                                    errors.push(format!("{name}: lookup failed"));
                                }
                            }
                            if filled > 0 {
                                app2.bump_media_epoch();
                            }
                        }
                        summary["steamgrid"] = json!({"filled": filled, "errors": errors});
                    } else {
                        summary["steamgrid"] = json!({"skipped": true});
                    }
                    Ok(summary)
                },
            ) {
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
                &json!({
                    "queued": true,
                    "import_batch_id": batch,
                    "match_job_id": match_job.get("job_id").cloned().unwrap_or(Value::Null),
                    "media_job_id": media_job.get("job_id").cloned().unwrap_or(Value::Null),
                    "preview_id": preview_id,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/metadata/scrape-settings" => {
            let mut updates = Map::new();
            for &(k, default) in SCRAPE_SETTING_KEYS {
                if let Some(v) = payload.get(k) {
                    updates.insert(k.to_owned(), Value::Bool(v.as_bool().unwrap_or(default)));
                }
            }
            if let Err(e) = ctx.app.transact_state(|st| {
                let Some(root) = st.as_object_mut() else {
                    return Ok(());
                };
                let settings = root
                    .entry("settings".to_owned())
                    .or_insert_with(|| Value::Object(Map::new()));
                if let Some(sm) = settings.as_object_mut() {
                    for (k, v) in &updates {
                        sm.insert(k.clone(), v.clone());
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            Some(json_response(
                StatusCode::OK,
                &scrape_settings_obj(&state),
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
    use serde_json::json;
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    const TOKEN: &str = "metadata-status-token";

    async fn get(app: Arc<AppState>, uri: &str) -> (StatusCode, serde_json::Value) {
        let request = Request::builder()
            .method(Method::GET)
            .uri(uri)
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", TOKEN)
            .body(Body::empty())
            .unwrap();
        let response = build_router(HttpState::new(app, None))
            .oneshot(request)
            .await
            .unwrap();
        let status = response.status();
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(serde_json::Value::Null),
        )
    }

    /// PC-92: `screenshots` is an array, so coverage has to look inside it, and
    /// a raw path outside the media roots is not coverage.
    #[tokio::test]
    async fn metadata_status_counts_screenshot_arrays_and_approves_paths() {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some(TOKEN.to_owned()),
        );
        let media = app.data_dir.join("media");
        std::fs::create_dir_all(&media).unwrap();
        let cover = media.join("cover.png");
        let shot = media.join("shot.png");
        std::fs::write(&cover, b"png").unwrap();
        std::fs::write(&shot, b"png").unwrap();

        let mut state = default_state();
        state["games"] = json!([
            {
                "game_id": "g1",
                "name": "Doom",
                "path": "/games/doom.wad",
                "cover": cover.to_string_lossy(),
                "screenshots": [shot.to_string_lossy()],
                "banner": "/etc/passwd",
            },
            {"game_id": "g2", "name": "Quake", "path": "/games/quake.wad"},
        ]);
        app.store.save(&state).unwrap();

        let (status, body) = get(Arc::clone(&app), "/api/v2/metadata/status").await;
        assert_eq!(status, StatusCode::OK);
        let coverage = &body["coverage"];
        assert_eq!(coverage["games"], json!(2));
        assert_eq!(
            coverage["with_screenshots"],
            json!(1),
            "an array of shots is coverage: {coverage}"
        );
        assert_eq!(coverage["with_cover"], json!(1));
        assert_eq!(
            coverage["with_banner"],
            json!(0),
            "a path outside the media roots is not coverage"
        );
    }
}
