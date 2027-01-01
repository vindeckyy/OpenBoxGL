//! Importer & storefront endpoints (`handlers/imports.py` + `/api/v2/steam/action`).

use std::collections::{BTreeMap, HashSet};
use std::path::Path;
use std::sync::Arc;

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_emulators::emulators::install_emulator;
use openbox_emulators::load_adapters;
use openbox_imports::state_imports::{
    apply_relink_selections, collect_import_sources, get_import_progress,
    import_folder_path_detailed, init_import_progress_if_new, normalize_relink_mode,
    set_import_progress, update_import_progress,
};
use openbox_imports::{
    STOREFRONT_SOURCES, add_exclusion, catalog_entries_to_games, esde_import, import_arcade,
    import_ea, import_epic, import_gog, import_heroic, import_loose_arcade, import_lutris,
    import_msu1, import_pico8, import_rpcs3_hdd, import_scummvm, import_steam, import_ubisoft,
    import_vita3k, import_whdload, import_xbox360_folder, launchbox_import, list_exclusions,
    merge_imported_games, read_storefront_status, remove_exclusion, storefront_catalog,
    storefront_scan_worker,
};
use openbox_platform::{expand_user, platform_features};
use openbox_runtime::AppState;
use serde_json::{Map, Value, json};

use crate::handlers::shared::{RequestCtx, bool_field, str_field};
use crate::middleware::{api_error_response, json_response, state_error_response};

fn emit_import_progress(app: &AppState, snapshot: &Value) {
    app.sse.broadcast_event("job.progress", snapshot);
}

fn initial_import_snapshot(job_id: &str, mode: &str, sources: &[String]) -> Value {
    let first_source = sources.first().cloned().unwrap_or_default();
    json!({
        "type": "import.scan",
        "active": true,
        "job_id": job_id,
        "mode": mode,
        "state": "queued",
        "phase": "scanning",
        "source_path": first_source,
        "current_path": "",
        "current_title": "",
        "current": 0,
        "total": sources.len(),
        "added": 0,
        "relinked": 0,
        "skipped": 0,
        "ambiguous": 0,
        "errors": 0,
        "sources": sources,
        "relinked_items": [],
        "pending_relinks": [],
        "ambiguous_relinks": [],
    })
}

/// Queue an async folder, watch-folder, or redo-all import job backed by `JobManager`.
pub(crate) fn queue_import_job(
    app: Arc<AppState>,
    mode: &str,
    folder: Option<String>,
    relink_mode: Option<String>,
    inspect_archives: Option<bool>,
) -> Result<Value, ApiError> {
    let clean_mode = mode.trim().to_ascii_lowercase();
    let (job_name, sources) = match clean_mode.as_str() {
        "folder" => {
            let raw = folder
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| ApiError::bad_request("Folder path is required."))?;
            let expanded = expand_user(Path::new(&raw));
            if !expanded.is_dir() {
                return Err(ApiError::bad_request(format!(
                    "Folder does not exist: {}",
                    expanded.display()
                )));
            }
            ("import-folder", vec![raw])
        }
        "watch" | "redo_all" => {
            let state = app
                .load_state_view()
                .map_err(|e| ApiError::state_unavailable(e.to_string()))?;
            let dirs = collect_import_sources(&state);
            let name = if clean_mode == "watch" {
                "import-watch"
            } else {
                "import-redo"
            };
            (name, dirs)
        }
        _ => {
            return Err(ApiError::bad_request(
                "mode must be 'folder', 'watch', or 'redo_all'.",
            ));
        }
    };

    let mode_for_worker = clean_mode.clone();
    let sources_for_worker = sources.clone();
    let app_for_worker = Arc::clone(&app);
    let input_meta = json!({"mode": clean_mode, "sources": sources});
    let relink_override = relink_mode.map(|m| normalize_relink_mode(Some(&m)).to_owned());

    let job = app
        .jobs
        .submit(
            job_name,
            true,
            Some("import.scan"),
            Some(&input_meta),
            move |jctx| {
                let job_id = jctx.job_id.clone();
                let mut total_added = 0usize;
                let mut total_found = 0usize;
                let mut total_relinked = 0usize;
                let mut total_skipped = 0usize;
                let mut total_ambiguous = 0usize;
                let mut total_errors = 0usize;
                let mut all_relinked_items = Vec::new();
                let mut all_pending_relinks = Vec::new();
                let mut all_ambiguous_relinks = Vec::new();
                let mut error_messages = Vec::new();
                let total_sources = sources_for_worker.len();

                let mut running_snap =
                    initial_import_snapshot(&job_id, &mode_for_worker, &sources_for_worker);
                running_snap["state"] = json!("running");
                running_snap["phase"] = json!("scanning");
                let snap = set_import_progress(&app_for_worker.data_dir, running_snap);
                emit_import_progress(&app_for_worker, &snap);
                jctx.progress(json!({
                    "phase": "scanning",
                    "current": 0,
                    "total": total_sources,
                    "message": format!("Scanning {total_sources} source folder(s)..."),
                }));

                for (src_idx, src) in sources_for_worker.iter().enumerate() {
                    if jctx.is_cancelled() {
                        let mut cancel_patch = Map::new();
                        cancel_patch.insert("active".into(), json!(false));
                        cancel_patch.insert("state".into(), json!("cancelled"));
                        cancel_patch.insert("phase".into(), json!("done"));
                        cancel_patch.insert("added".into(), json!(total_added));
                        cancel_patch.insert("relinked".into(), json!(total_relinked));
                        cancel_patch.insert("skipped".into(), json!(total_skipped));
                        cancel_patch.insert("ambiguous".into(), json!(total_ambiguous));
                        cancel_patch.insert("errors".into(), json!(total_errors));
                        let cancelled_snap =
                            update_import_progress(&app_for_worker.data_dir, &cancel_patch);
                        emit_import_progress(&app_for_worker, &cancelled_snap);
                        return Ok(json!({
                            "cancelled": true,
                            "added": total_added,
                            "found": total_found,
                            "relinked": total_relinked,
                            "skipped": total_skipped,
                            "ambiguous": total_ambiguous,
                            "errors": error_messages,
                        }));
                    }

                    let app_cb = Arc::clone(&app_for_worker);
                    let jctx_cb = jctx.clone();
                    let base_added = total_added;
                    let base_relinked = total_relinked;
                    let base_skipped = total_skipped;
                    let base_ambiguous = total_ambiguous;
                    let base_errors = total_errors;
                    let src_label = src.clone();
                    let progress_cb = move |ev: &Value| {
                        let mut patch = Map::new();
                        patch.insert("active".into(), json!(true));
                        patch.insert("state".into(), json!("running"));
                        if let Some(obj) = ev.as_object() {
                            for k in ["phase", "source_path", "current_path", "current_title", "current", "total"] {
                                if let Some(v) = obj.get(k) {
                                    patch.insert(k.to_owned(), v.clone());
                                }
                            }
                            let a = obj.get("added").and_then(Value::as_u64).unwrap_or(0) as usize;
                            let r = obj.get("relinked").and_then(Value::as_u64).unwrap_or(0) as usize;
                            let s = obj.get("skipped").and_then(Value::as_u64).unwrap_or(0) as usize;
                            let amb = obj.get("ambiguous").and_then(Value::as_u64).unwrap_or(0) as usize;
                            patch.insert("added".into(), json!(base_added + a));
                            patch.insert("relinked".into(), json!(base_relinked + r));
                            patch.insert("skipped".into(), json!(base_skipped + s));
                            patch.insert("ambiguous".into(), json!(base_ambiguous + amb));
                            patch.insert("errors".into(), json!(base_errors));
                        }
                        let snap = update_import_progress(&app_cb.data_dir, &patch);
                        emit_import_progress(&app_cb, &snap);
                        let phase = ev.get("phase").and_then(Value::as_str).unwrap_or("importing");
                        let cur = ev.get("current").and_then(Value::as_i64).unwrap_or(0);
                        let tot = ev.get("total").and_then(Value::as_i64).unwrap_or(0);
                        let title = ev.get("current_title").and_then(Value::as_str).unwrap_or(&src_label);
                        jctx_cb.progress(json!({
                            "phase": phase,
                            "current": cur,
                            "total": tot,
                            "message": format!("Importing {title}"),
                        }));
                    };

                    match import_folder_path_detailed(
                        &app_for_worker,
                        src,
                        false,
                        None,
                        relink_override.as_deref(),
                        inspect_archives,
                        Some(&progress_cb),
                    ) {
                        Ok(res) => {
                            total_added += res.added;
                            total_found += res.found;
                            total_relinked += res.relinked;
                            total_skipped += res.skipped;
                            total_ambiguous += res.ambiguous_relinks.len();
                            all_relinked_items.extend(res.relinked_items);
                            all_pending_relinks.extend(res.pending_relinks);
                            all_ambiguous_relinks.extend(res.ambiguous_relinks);
                        }
                        Err(err) => {
                            total_errors += 1;
                            error_messages.push(format!("{src}: {}", err.message));
                        }
                    }

                    let mut step_patch = Map::new();
                    step_patch.insert("source_path".into(), json!(src));
                    step_patch.insert("current".into(), json!(src_idx + 1));
                    step_patch.insert("total".into(), json!(total_sources));
                    step_patch.insert("added".into(), json!(total_added));
                    step_patch.insert("relinked".into(), json!(total_relinked));
                    step_patch.insert("skipped".into(), json!(total_skipped));
                    step_patch.insert("ambiguous".into(), json!(total_ambiguous));
                    step_patch.insert("errors".into(), json!(total_errors));
                    step_patch.insert("relinked_items".into(), Value::Array(all_relinked_items.clone()));
                    step_patch.insert("pending_relinks".into(), Value::Array(all_pending_relinks.clone()));
                    step_patch.insert("ambiguous_relinks".into(), Value::Array(all_ambiguous_relinks.clone()));
                    let step_snap = update_import_progress(&app_for_worker.data_dir, &step_patch);
                    emit_import_progress(&app_for_worker, &step_snap);
                }

                if total_added > 0 || total_relinked > 0 {
                    app_for_worker.media_probe.clear_caches();
                }
                let final_state = if jctx.is_cancelled() {
                    "cancelled"
                } else if total_errors > 0 && total_added == 0 && total_relinked == 0 && total_sources > 0 {
                    "failed"
                } else {
                    "succeeded"
                };
                let mut done_patch = Map::new();
                done_patch.insert("active".into(), json!(false));
                done_patch.insert("state".into(), json!(final_state));
                done_patch.insert("phase".into(), json!("done"));
                done_patch.insert("current".into(), json!(total_sources));
                done_patch.insert("total".into(), json!(total_sources));
                done_patch.insert("added".into(), json!(total_added));
                done_patch.insert("relinked".into(), json!(total_relinked));
                done_patch.insert("skipped".into(), json!(total_skipped));
                done_patch.insert("ambiguous".into(), json!(total_ambiguous));
                done_patch.insert("errors".into(), json!(total_errors));
                done_patch.insert("relinked_items".into(), Value::Array(all_relinked_items.clone()));
                done_patch.insert("pending_relinks".into(), Value::Array(all_pending_relinks.clone()));
                done_patch.insert("ambiguous_relinks".into(), Value::Array(all_ambiguous_relinks.clone()));
                let done_snap = update_import_progress(&app_for_worker.data_dir, &done_patch);
                emit_import_progress(&app_for_worker, &done_snap);
                jctx.progress(json!({
                    "phase": "done",
                    "current": total_sources,
                    "total": total_sources,
                    "message": format!("Import complete: {total_added} added, {total_relinked} relinked"),
                }));

                Ok(json!({
                    "added": total_added,
                    "found": total_found,
                    "relinked": total_relinked,
                    "skipped": total_skipped,
                    "ambiguous": total_ambiguous,
                    "errors": error_messages,
                }))
            },
        )
        .map_err(ApiError::job_state_conflict)?;

    let job_id = job
        .get("job_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if let Some(queued_snap) = init_import_progress_if_new(
        &app.data_dir,
        initial_import_snapshot(&job_id, &clean_mode, &sources),
    ) {
        emit_import_progress(&app, &queued_snap);
    }

    Ok(json!({
        "ok": true,
        "job_id": job_id,
        "status": "queued",
        "mode": clean_mode,
        "sources": sources,
    }))
}

fn extract_import_options(
    payload: &Map<String, Value>,
    supplied_plan: Option<&Value>,
    invalid_code: Option<&str>,
) -> Result<Value, ApiError> {
    if let Some(val) = payload.get("options") {
        match val {
            Value::Null => {}
            Value::Object(_) => return Ok(val.clone()),
            _ => {
                let mut err = ApiError::bad_request("options must be an object.");
                if let Some(code) = invalid_code {
                    err = err.with_code(code);
                }
                return Err(err);
            }
        }
    }
    if let Some(plan_opts) = supplied_plan.and_then(|p| p.get("options")) {
        match plan_opts {
            Value::Null => {}
            Value::Object(_) => return Ok(plan_opts.clone()),
            _ => {
                let mut err = ApiError::bad_request("plan.options must be an object.");
                if let Some(code) = invalid_code {
                    err = err.with_code(code);
                }
                return Err(err);
            }
        }
    }
    Ok(json!({}))
}

fn optional_non_empty_str_field(
    payload: &Map<String, Value>,
    key: &str,
    invalid_code: Option<&str>,
) -> Result<Option<String>, ApiError> {
    match payload.get(key) {
        None => Ok(None),
        Some(Value::String(s)) if !s.trim().is_empty() => Ok(Some(s.trim().to_owned())),
        Some(_) => {
            let mut err = ApiError::bad_request(format!("{key} must be a non-empty string."));
            if let Some(code) = invalid_code {
                err = err.with_code(code);
            }
            Err(err)
        }
    }
}

fn required_folder_path(payload: &Map<String, Value>) -> Result<String, ApiError> {
    let val = payload
        .get("folder")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if val.is_empty() {
        return Err(ApiError::bad_request("Folder path is required."));
    }
    Ok(val.to_owned())
}

/// Read an external store id as text.
///
/// Python keys deduplication on `str(game.get("steam_app_id", ""))`, so a library
/// entry storing `367520` as a JSON number must key the same game as the imported
/// `"367520"` string instead of collapsing every numeric id onto `""` (RH-111).
fn id_text(game: &Value, key: &str) -> String {
    match game.get(key) {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Number(number)) => number.to_string(),
        _ => String::new(),
    }
}

fn require_native_storefronts(source: &str) -> Result<(), ApiError> {
    if !platform_features().native_storefronts {
        return Err(ApiError::bad_request(format!(
            "{} import is only available on Windows.",
            source.to_uppercase()
        )));
    }
    Ok(())
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/storefronts" => {
            let features = platform_features();
            let mut sources = vec!["steam", "gameyfin"];
            if features.heroic {
                sources.push("heroic");
            }
            if features.lutris {
                sources.push("lutris");
            }
            if features.native_storefronts {
                sources.extend(["gog", "ea", "ubisoft"]);
            }
            let mut storefronts: Vec<Value> = sources
                .into_iter()
                .map(|src| {
                    let mut chars = src.chars();
                    let name = match chars.next() {
                        Some(first) => format!("{}{}", first.to_uppercase(), chars.as_str()),
                        None => String::new(),
                    };
                    json!({
                        "id": src,
                        "name": name,
                        "kind": "builtin",
                        "installed": true,
                    })
                })
                .collect();
            for mut item in openbox_plugins::storefront::list_storefront_plugins(
                &ctx.app.data_dir.join("plugins"),
            ) {
                if let Some(obj) = item.as_object_mut() {
                    obj.insert("kind".into(), json!("plugin"));
                    // Plugin storefronts have no install state yet; Python emits an
                    // explicit `null` so the row shape stays stable (RH-110).
                    obj.insert("installed".into(), Value::Null);
                }
                storefronts.push(item);
            }
            Some(json_response(
                StatusCode::OK,
                &json!({"storefronts": storefronts}),
                ctx.instance,
            ))
        }
        "/api/v2/storefront/status" => {
            let st = read_storefront_status(&ctx.app.data_dir);
            Some(json_response(StatusCode::OK, &st, ctx.instance))
        }
        "/api/v2/storefront/catalog" => {
            let source = ctx.query_first("source").unwrap_or_default();
            let state_view = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state_view
                .get("settings")
                .cloned()
                .unwrap_or_else(|| json!({}));
            match storefront_catalog(&source, &settings) {
                Ok(catalog) => Some(json_response(
                    StatusCode::OK,
                    &json!({"catalog": catalog}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/exclusions" => match ctx.app.load_state_view() {
            Ok(state) => Some(json_response(
                StatusCode::OK,
                &json!({"exclusions": list_exclusions(&state)}),
                ctx.instance,
            )),
            Err(err) => Some(api_error_response(
                &ApiError::state_unavailable(err.to_string()),
                ctx.request_id,
                ctx.instance,
            )),
        },
        "/api/v2/import/progress" => {
            let snap = get_import_progress(&ctx.app.data_dir);
            Some(json_response(StatusCode::OK, &snap, ctx.instance))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/storefront/scan" => {
            let mut known: Vec<String> =
                STOREFRONT_SOURCES.iter().map(|s| (*s).to_owned()).collect();
            let plugins_dir = ctx.app.data_dir.join("plugins");
            for p in openbox_plugins::storefront::list_storefront_plugins(&plugins_dir) {
                if let Some(pid) = p.get("plugin_id").and_then(Value::as_str)
                    && !pid.is_empty()
                {
                    let key = format!("plugin:{pid}");
                    if !known.contains(&key) {
                        known.push(key);
                    }
                }
            }
            let sources: Vec<String> = match payload.get("sources") {
                None | Some(Value::Null) => known.clone(),
                Some(Value::Array(arr)) if arr.len() <= 20 => {
                    let mut out = Vec::new();
                    for v in arr {
                        let s = v.as_str().unwrap_or("").trim().to_lowercase();
                        if !known.contains(&s) {
                            let disp = if s.is_empty() { "(blank)" } else { s.as_str() };
                            return Some(api_error_response(
                                &ApiError::bad_request(format!(
                                    "Unknown storefront source: {disp}"
                                )),
                                ctx.request_id,
                                ctx.instance,
                            ));
                        }
                        if !out.contains(&s) {
                            out.push(s);
                        }
                    }
                    out
                }
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("sources must be a list of storefront ids."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            if sources.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("At least one storefront source is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let include_uninstalled = payload
                .get("include_uninstalled")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let app = Arc::clone(&ctx.app);
            let src_clone = sources.clone();
            let job = match ctx.app.jobs.submit(
                "storefront-scan",
                true,
                Some("storefront.scan"),
                None,
                move |_ctx| {
                    storefront_scan_worker(&app, &src_clone, include_uninstalled)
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
            Some(json_response(
                StatusCode::ACCEPTED,
                &json!({
                    "job_id": job.get("job_id").cloned().unwrap_or(Value::Null),
                    "sources": sources,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/storefront/import" => {
            let source = str_field(payload, "source");
            if source.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("source is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let source_key = source.to_lowercase();
            let is_plugin_source = source_key.starts_with("plugin:");
            if !is_plugin_source && !STOREFRONT_SOURCES.contains(&source_key.as_str()) {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "Storefront source must be steam, heroic, lutris, gameyfin, or plugin:<id>.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let state_view = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let settings = state_view
                .get("settings")
                .cloned()
                .unwrap_or_else(|| json!({}));
            let mut imported = if is_plugin_source {
                let plugin_id = source_key.trim_start_matches("plugin:");
                let plugins_dir = ctx.app.data_dir.join("plugins");
                let db_path = ctx.app.data_dir.join("metadata.db");
                match openbox_plugins::storefront::plugin_storefront_import(
                    &plugins_dir,
                    plugin_id,
                    None,
                    bool_field(payload, "installed_only"),
                    bool_field(payload, "uninstalled_only"),
                    30,
                    Some(&state_view),
                    db_path.is_file().then_some(db_path.as_path()),
                    Some(&ctx.app.root_dir),
                ) {
                    Ok(games) => games,
                    Err(err) => {
                        return Some(api_error_response(
                            &ApiError::bad_request(err),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else if source_key == "gameyfin" {
                let empty = Map::new();
                let smap = settings.as_object().unwrap_or(&empty);
                match openbox_integrations::gameyfin::catalog_gameyfin(smap) {
                    Ok((entries, _)) => catalog_entries_to_games(
                        &entries,
                        bool_field(payload, "uninstalled_only"),
                        bool_field(payload, "installed_only"),
                    ),
                    Err(err) => {
                        return Some(api_error_response(
                            &ApiError::bad_request(err),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                let catalog = match storefront_catalog(&source_key, &settings) {
                    Ok(c) => c,
                    Err(err) => {
                        return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                    }
                };
                catalog_entries_to_games(
                    &catalog,
                    bool_field(payload, "uninstalled_only"),
                    bool_field(payload, "installed_only"),
                )
            };
            if bool_field(payload, "only_new")
                && let Ok(state) = ctx.app.load_state_view()
                && let Some(existing_games) = state.get("games").and_then(Value::as_array)
            {
                let mut existing_ids: HashSet<String> = HashSet::new();
                for g in existing_games {
                    for id_key in [
                        "steam_app_id",
                        "heroic_app_id",
                        "lutris_id",
                        "gameyfin_id",
                        "source_identity",
                    ] {
                        if let Some(v) = g.get(id_key) {
                            let s = match v {
                                Value::String(s) => s.trim().to_owned(),
                                Value::Number(n) => n.to_string(),
                                _ => String::new(),
                            };
                            if !s.is_empty() {
                                existing_ids.insert(format!("{id_key}:{s}"));
                            }
                        }
                    }
                }
                imported.retain(|g| {
                    for id_key in [
                        "steam_app_id",
                        "heroic_app_id",
                        "lutris_id",
                        "gameyfin_id",
                        "source_identity",
                    ] {
                        if let Some(v) = g.get(id_key) {
                            let s = match v {
                                Value::String(s) => s.trim().to_owned(),
                                Value::Number(n) => n.to_string(),
                                _ => String::new(),
                            };
                            if !s.is_empty() && existing_ids.contains(&format!("{id_key}:{s}")) {
                                return false;
                            }
                        }
                    }
                    true
                });
            }
            let imp_len = imported.len();
            let sk = source_key.clone();
            match merge_imported_games(&ctx.app, imported, |g| match sk.as_str() {
                "steam" => vec!["steam".into(), id_text(g, "steam_app_id")],
                "heroic" => vec![
                    "heroic".into(),
                    g.get("source")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    id_text(g, "heroic_app_id"),
                ],
                "lutris" => vec!["lutris".into(), id_text(g, "lutris_id")],
                s if s.starts_with("plugin:") => vec![
                    "plugin".into(),
                    s.trim_start_matches("plugin:").to_owned(),
                    id_text(g, "plugin_store_id"),
                ],
                _ => vec!["gameyfin".into(), id_text(g, "gameyfin_id")],
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found, "imported": imp_len}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let chosen = payload.get("chosen_emulators").and_then(Value::as_object);
            let relink_mode = payload
                .get("relink_mode")
                .and_then(Value::as_str)
                .map(|s| normalize_relink_mode(Some(s)));
            let inspect_archives = payload.get("inspect_archives").and_then(Value::as_bool);
            let start_snap = set_import_progress(
                &ctx.app.data_dir,
                json!({
                    "type": "import.scan",
                    "active": true,
                    "job_id": "",
                    "mode": "folder",
                    "state": "running",
                    "phase": "scanning",
                    "source_path": folder,
                    "current_path": folder,
                    "current_title": folder.rsplit(['/', '\\']).next().unwrap_or(&folder),
                    "current": 0,
                    "total": 0,
                    "added": 0,
                    "relinked": 0,
                    "skipped": 0,
                    "ambiguous": 0,
                    "errors": 0,
                    "sources": [folder],
                    "relinked_items": [],
                    "pending_relinks": [],
                    "ambiguous_relinks": [],
                }),
            );
            emit_import_progress(&ctx.app, &start_snap);
            let app_cb = Arc::clone(&ctx.app);
            let progress_cb = move |ev: &Value| {
                if let Some(patch) = ev.as_object() {
                    let snap = update_import_progress(&app_cb.data_dir, patch);
                    emit_import_progress(&app_cb, &snap);
                }
            };
            match import_folder_path_detailed(
                &ctx.app,
                &folder,
                true,
                chosen,
                relink_mode,
                inspect_archives,
                Some(&progress_cb),
            ) {
                Ok(res) => {
                    ctx.app.media_probe.clear_caches();
                    let mut done_patch = Map::new();
                    done_patch.insert("active".into(), json!(false));
                    done_patch.insert("state".into(), json!("succeeded"));
                    done_patch.insert("phase".into(), json!("done"));
                    done_patch.insert("current".into(), json!(res.found));
                    done_patch.insert("total".into(), json!(res.found));
                    done_patch.insert("added".into(), json!(res.added));
                    done_patch.insert("relinked".into(), json!(res.relinked));
                    done_patch.insert("skipped".into(), json!(res.skipped));
                    done_patch.insert("ambiguous".into(), json!(res.ambiguous_relinks.len()));
                    done_patch.insert("relinked_items".into(), json!(res.relinked_items));
                    done_patch.insert("pending_relinks".into(), json!(res.pending_relinks));
                    done_patch.insert("ambiguous_relinks".into(), json!(res.ambiguous_relinks));
                    let done_snap = update_import_progress(&ctx.app.data_dir, &done_patch);
                    emit_import_progress(&ctx.app, &done_snap);
                    Some(json_response(StatusCode::OK, &res.to_json(), ctx.instance))
                }
                Err(err) => {
                    let mut fail_patch = Map::new();
                    fail_patch.insert("active".into(), json!(false));
                    fail_patch.insert("state".into(), json!("failed"));
                    fail_patch.insert("phase".into(), json!("done"));
                    fail_patch.insert("errors".into(), json!(1));
                    let fail_snap = update_import_progress(&ctx.app.data_dir, &fail_patch);
                    emit_import_progress(&ctx.app, &fail_snap);
                    Some(api_error_response(&err, ctx.request_id, ctx.instance))
                }
            }
        }
        "/api/v2/import/run" => {
            let mode = str_field(payload, "mode");
            let folder = payload
                .get("folder")
                .and_then(Value::as_str)
                .map(ToOwned::to_owned);
            let relink_mode = payload
                .get("relink_mode")
                .and_then(Value::as_str)
                .map(ToOwned::to_owned);
            let inspect_archives = payload.get("inspect_archives").and_then(Value::as_bool);
            match queue_import_job(
                Arc::clone(&ctx.app),
                mode,
                folder,
                relink_mode,
                inspect_archives,
            ) {
                Ok(body) => Some(json_response(StatusCode::ACCEPTED, &body, ctx.instance)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/relink" => {
            let Some(selections) = payload.get("selections").and_then(Value::as_array) else {
                return Some(api_error_response(
                    &ApiError::bad_request("selections must be an array."),
                    ctx.request_id,
                    ctx.instance,
                ));
            };
            match apply_relink_selections(&ctx.app, selections) {
                Ok(body) => {
                    if body.get("relinked").and_then(Value::as_u64).unwrap_or(0) > 0 {
                        ctx.app.media_probe.clear_caches();
                    }
                    Some(json_response(StatusCode::OK, &body, ctx.instance))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/wizard" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let chosen = match payload.get("chosen_emulators") {
                None => Map::new(),
                Some(Value::Object(m)) => m.clone(),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("chosen_emulators must be an object."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let res = match import_folder_path_detailed(
                &ctx.app,
                &folder,
                true,
                Some(&chosen),
                None,
                None,
                None,
            ) {
                Ok(r) => r,
                Err(err) => {
                    return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                }
            };
            let (added, found, recommendations) = (res.added, res.found, res.recommendations);
            let mut installs = Vec::new();
            let mut profiles: BTreeMap<String, String> = BTreeMap::new();
            let mut managed = HashSet::new();
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            for val in chosen.values() {
                let app_id = val.as_str().unwrap_or("").trim();
                if app_id.is_empty() {
                    continue;
                }
                if let Ok(installed_profiles) = install_emulator(&adapters, app_id) {
                    for (k, v) in installed_profiles {
                        if let Some(s) = v.as_str() {
                            profiles.insert(k, s.to_owned());
                        }
                    }
                    if app_id == "org.mamedev.MAME" {
                        managed.insert("mame".to_owned());
                    } else if app_id == "org.libretro.RetroArch" {
                        managed.insert("retroarch".to_owned());
                    }
                    installs.push(app_id.to_owned());
                }
            }
            if (!profiles.is_empty() || !managed.is_empty())
                && let Err(err) = ctx.app.transact_state(|state| {
                    if let Some(pm) = state.get_mut("profiles").and_then(Value::as_object_mut) {
                        for (k, v) in &profiles {
                            pm.entry(k.clone())
                                .or_insert_with(|| Value::String(v.clone()));
                        }
                    }
                    if let Some(obj) = state.as_object_mut() {
                        let es = obj
                            .entry("emulator_settings".to_owned())
                            .or_insert_with(|| Value::Object(Map::new()));
                        if let Some(esm) = es.as_object_mut() {
                            for eid in &managed {
                                let entry = esm
                                    .entry(eid.clone())
                                    .or_insert_with(|| Value::Object(Map::new()));
                                if let Some(em) = entry.as_object_mut() {
                                    em.insert("managed".into(), Value::Bool(true));
                                }
                            }
                        }
                    }
                    Ok(())
                })
            {
                return Some(state_error_response(&err, ctx.request_id, ctx.instance));
            }
            ctx.app.media_probe.clear_caches();
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "added": added,
                    "found": found,
                    "recommendations": recommendations,
                    "installed": installs,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/import/xbox360" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            match import_xbox360_folder(&folder, str_field(payload, "command")).and_then(|imp| {
                merge_imported_games(&ctx.app, imp, |g| {
                    vec![
                        "path".into(),
                        g.get("path")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    ]
                })
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/loose-arcade" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            match import_loose_arcade(&folder, str_field(payload, "command")).and_then(|imp| {
                merge_imported_games(&ctx.app, imp, |g| {
                    vec![
                        "path".into(),
                        g.get("path")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    ]
                })
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/watch" => {
            let folders: Vec<String> = ctx
                .app
                .load_state_view()
                .ok()
                .and_then(|s| {
                    s.get("settings")
                        .and_then(|st| st.get("watch_folders"))
                        .and_then(Value::as_array)
                        .map(|a| {
                            a.iter()
                                .filter_map(Value::as_str)
                                .map(ToOwned::to_owned)
                                .collect()
                        })
                })
                .unwrap_or_default();
            let relink_mode = payload
                .get("relink_mode")
                .and_then(Value::as_str)
                .map(|s| normalize_relink_mode(Some(s)));
            let mut added = 0usize;
            let mut found = 0usize;
            let mut relinked = 0usize;
            let mut skipped = 0usize;
            let mut errors = Vec::new();
            let mut relinked_items = Vec::new();
            let mut pending_relinks = Vec::new();
            let mut ambiguous_relinks = Vec::new();
            let start_snap = set_import_progress(
                &ctx.app.data_dir,
                initial_import_snapshot("", "watch", &folders),
            );
            emit_import_progress(&ctx.app, &start_snap);
            for (idx, folder) in folders.iter().enumerate() {
                let app_cb = Arc::clone(&ctx.app);
                let base_a = added;
                let base_r = relinked;
                let base_s = skipped;
                let base_amb = ambiguous_relinks.len();
                let base_e = errors.len();
                let progress_cb = move |ev: &Value| {
                    if let Some(obj) = ev.as_object() {
                        let mut patch = Map::new();
                        patch.insert("active".into(), json!(true));
                        patch.insert("state".into(), json!("running"));
                        for k in [
                            "phase",
                            "source_path",
                            "current_path",
                            "current_title",
                            "current",
                            "total",
                        ] {
                            if let Some(v) = obj.get(k) {
                                patch.insert(k.to_owned(), v.clone());
                            }
                        }
                        patch.insert(
                            "added".into(),
                            json!(
                                base_a
                                    + obj.get("added").and_then(Value::as_u64).unwrap_or(0)
                                        as usize
                            ),
                        );
                        patch.insert(
                            "relinked".into(),
                            json!(
                                base_r
                                    + obj.get("relinked").and_then(Value::as_u64).unwrap_or(0)
                                        as usize
                            ),
                        );
                        patch.insert(
                            "skipped".into(),
                            json!(
                                base_s
                                    + obj.get("skipped").and_then(Value::as_u64).unwrap_or(0)
                                        as usize
                            ),
                        );
                        patch.insert(
                            "ambiguous".into(),
                            json!(
                                base_amb
                                    + obj.get("ambiguous").and_then(Value::as_u64).unwrap_or(0)
                                        as usize
                            ),
                        );
                        patch.insert("errors".into(), json!(base_e));
                        let snap = update_import_progress(&app_cb.data_dir, &patch);
                        emit_import_progress(&app_cb, &snap);
                    }
                };
                match import_folder_path_detailed(
                    &ctx.app,
                    folder,
                    false,
                    None,
                    relink_mode,
                    None,
                    Some(&progress_cb),
                ) {
                    Ok(res) => {
                        added += res.added;
                        found += res.found;
                        relinked += res.relinked;
                        skipped += res.skipped;
                        relinked_items.extend(res.relinked_items);
                        pending_relinks.extend(res.pending_relinks);
                        ambiguous_relinks.extend(res.ambiguous_relinks);
                    }
                    Err(err) => errors.push(err.message),
                }
                let mut step_patch = Map::new();
                step_patch.insert("current".into(), json!(idx + 1));
                step_patch.insert("total".into(), json!(folders.len()));
                let _ = update_import_progress(&ctx.app.data_dir, &step_patch);
            }
            if added > 0 || relinked > 0 {
                ctx.app.media_probe.clear_caches();
            }
            let mut done_patch = Map::new();
            done_patch.insert("active".into(), json!(false));
            done_patch.insert("state".into(), json!("succeeded"));
            done_patch.insert("phase".into(), json!("done"));
            done_patch.insert("added".into(), json!(added));
            done_patch.insert("relinked".into(), json!(relinked));
            done_patch.insert("skipped".into(), json!(skipped));
            done_patch.insert("ambiguous".into(), json!(ambiguous_relinks.len()));
            done_patch.insert("errors".into(), json!(errors.len()));
            done_patch.insert("relinked_items".into(), json!(relinked_items));
            done_patch.insert("pending_relinks".into(), json!(pending_relinks));
            done_patch.insert("ambiguous_relinks".into(), json!(ambiguous_relinks));
            let done_snap = update_import_progress(&ctx.app.data_dir, &done_patch);
            emit_import_progress(&ctx.app, &done_snap);
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "added": added,
                    "found": found,
                    "errors": errors,
                    "relinked": relinked,
                    "relinked_items": relinked_items,
                    "pending_relinks": pending_relinks,
                    "ambiguous_relinks": ambiguous_relinks,
                    "skipped": skipped,
                }),
                ctx.instance,
            ))
        }
        "/api/v2/import/steam" => {
            let mut errors = Vec::new();
            let imported = import_steam(None, &mut errors);
            match merge_imported_games(&ctx.app, imported, |g| {
                vec!["steam".into(), id_text(g, "steam_app_id")]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found, "errors": errors}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/heroic" => match import_heroic(None).and_then(|imp| {
            merge_imported_games(&ctx.app, imp, |g| {
                vec![
                    "heroic".into(),
                    g.get("source")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    id_text(g, "heroic_app_id"),
                ]
            })
        }) {
            Ok((added, found)) => {
                ctx.app.media_probe.clear_caches();
                Some(json_response(
                    StatusCode::OK,
                    &json!({"added": added, "found": found}),
                    ctx.instance,
                ))
            }
            Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
        },
        "/api/v2/import/lutris" => match import_lutris(None).and_then(|imp| {
            merge_imported_games(&ctx.app, imp, |g| {
                vec!["lutris".into(), id_text(g, "lutris_id")]
            })
        }) {
            Ok((added, found)) => {
                ctx.app.media_probe.clear_caches();
                Some(json_response(
                    StatusCode::OK,
                    &json!({"added": added, "found": found}),
                    ctx.instance,
                ))
            }
            Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
        },
        "/api/v2/import/epic" => {
            let imported = import_epic();
            match merge_imported_games(&ctx.app, imported, |g| {
                vec!["epic".into(), id_text(g, "heroic_app_id")]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/gog" | "/api/v2/import/ea" | "/api/v2/import/ubisoft" => {
            let (source, id_field) = match ctx.path {
                "/api/v2/import/gog" => ("gog", "gog_id"),
                "/api/v2/import/ea" => ("ea", "ea_id"),
                _ => ("ubisoft", "ubisoft_id"),
            };
            if let Err(err) = require_native_storefronts(source) {
                return Some(api_error_response(&err, ctx.request_id, ctx.instance));
            }
            let mut errors = Vec::new();
            let imported = match source {
                "gog" => import_gog(&mut errors),
                "ea" => import_ea(&mut errors),
                _ => import_ubisoft(&mut errors),
            };
            match merge_imported_games(&ctx.app, imported, |g| {
                vec![source.to_owned(), id_text(g, id_field)]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found, "errors": errors}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/arcade" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let skip_inputs: Vec<String> = match payload.get("skip_inputs") {
                None | Some(Value::Null) => Vec::new(),
                Some(Value::Array(arr)) if arr.len() <= 20 => arr
                    .iter()
                    .filter_map(Value::as_str)
                    .map(ToOwned::to_owned)
                    .collect(),
                _ => {
                    return Some(api_error_response(
                        &ApiError::bad_request("skip_inputs must be a list of input types."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let players = {
                let p = str_field(payload, "players");
                if p.is_empty() { "any" } else { p }
            };
            let source = {
                let s = str_field(payload, "source");
                if s.is_empty() { "MAME" } else { s }
            };
            let imported = match import_arcade(
                &folder,
                str_field(payload, "dat"),
                str_field(payload, "command"),
                source,
                players,
                bool_field(payload, "skip_chd"),
                &skip_inputs,
            ) {
                Ok(g) => g,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let make_playlists = bool_field(payload, "make_playlists");
            let found = imported.len();
            let mut counts = Map::new();
            for kind in ["parent", "merged", "split", "non-merged"] {
                let c = imported
                    .iter()
                    .filter(|g| g.get("set_type").and_then(Value::as_str) == Some(kind))
                    .count();
                counts.insert(kind.to_owned(), json!(c));
            }
            let mut added = 0usize;
            if let Err(err) = ctx.app.transact_state(|state| {
                let existing: HashSet<(String, String)> = state
                    .get("games")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|g| {
                                let rn = g.get("rom_name").and_then(Value::as_str)?;
                                if rn.is_empty() {
                                    return None;
                                }
                                let src = g.get("source").and_then(Value::as_str).unwrap_or("");
                                Some((src.to_owned(), rn.to_owned()))
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                let ts = jiff::Timestamp::now()
                    .strftime("%Y-%m-%dT%H:%M:%S")
                    .to_string();
                let mut new_games = Vec::new();
                for g in &imported {
                    let key = (
                        g.get("source").and_then(Value::as_str).unwrap_or("").to_owned(),
                        g.get("rom_name").and_then(Value::as_str).unwrap_or("").to_owned(),
                    );
                    if !existing.contains(&key) {
                        let mut item = g.clone();
                        if let Some(m) = item.as_object_mut() {
                            m.insert("added_at".into(), Value::String(ts.clone()));
                        }
                        new_games.push(item);
                    }
                }
                added = new_games.len();
                if let Some(Value::Array(games)) = state.get_mut("games") {
                    games.extend(new_games);
                }
                if make_playlists
                    && let Some(obj) = state.as_object_mut()
                {
                    let pls = obj
                        .entry("playlists".to_owned())
                        .or_insert_with(|| Value::Array(Vec::new()));
                    if let Some(arr) = pls.as_array_mut() {
                        let names: HashSet<String> = arr
                            .iter()
                            .filter_map(|i| i.get("name").and_then(Value::as_str).map(ToOwned::to_owned))
                            .collect();
                        if !names.contains("Vertical") {
                            arr.push(json!({"name": "Vertical", "type": "filter", "rules": {"vertical": true}}));
                        }
                        if !names.contains("Requires CHD") {
                            arr.push(json!({"name": "Requires CHD", "type": "filter", "rules": {"requires_chd": true}}));
                        }
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&err, ctx.request_id, ctx.instance));
            }
            ctx.app.media_probe.clear_caches();
            let playlists = if make_playlists {
                json!(["Vertical", "Requires CHD"])
            } else {
                json!([])
            };
            Some(json_response(
                StatusCode::OK,
                &json!({"added": added, "found": found, "sets": Value::Object(counts), "playlists": playlists}),
                ctx.instance,
            ))
        }
        "/api/v2/import/scummvm" => {
            let imp = import_scummvm(None, None);
            match merge_imported_games(&ctx.app, imp, |g| {
                vec!["scummvm".into(), id_text(g, "scummvm_id")]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/rpcs3" => {
            let mut errs = Vec::new();
            let imp = import_rpcs3_hdd(None, &mut errs, None);
            match merge_imported_games(&ctx.app, imp, |g| {
                vec![
                    "rpcs3".into(),
                    g.get("path")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                ]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/vita3k" => {
            let imp = import_vita3k(None, None);
            match merge_imported_games(&ctx.app, imp, |g| {
                vec![
                    "vita3k".into(),
                    g.get("path")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                ]
            }) {
                Ok((added, found)) => {
                    ctx.app.media_probe.clear_caches();
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/pico8" | "/api/v2/import/msu1" | "/api/v2/import/whdload" => {
            let folder = match required_folder_path(payload) {
                Ok(f) => f,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let mut errors = Vec::new();
            let (label, res) = match ctx.path {
                "/api/v2/import/pico8" => ("pico-8", import_pico8(&folder, &mut errors)),
                "/api/v2/import/msu1" => ("msu-1", import_msu1(&folder, &mut errors)),
                _ => ("whdload", import_whdload(&folder, &mut errors)),
            };
            match res.and_then(|imp| {
                merge_imported_games(&ctx.app, imp, |g| {
                    vec![
                        label.to_owned(),
                        g.get("path")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    ]
                })
            }) {
                Ok((added, found)) => {
                    errors.truncate(100);
                    Some(json_response(
                        StatusCode::OK,
                        &json!({"added": added, "found": found, "errors": errors}),
                        ctx.instance,
                    ))
                }
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/exclusions" => {
            let source = str_field(payload, "source").to_owned();
            let external_id = str_field(payload, "external_id").to_owned();
            if source.is_empty() || external_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("source and external_id are required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let heroic_source = str_field(payload, "heroic_source").to_owned();
            let mut entry_res: Result<Value, ApiError> = Ok(Value::Null);
            let tx = ctx.app.transact_state(|state| {
                entry_res = add_exclusion(state, &source, &external_id, &heroic_source);
                if let Err(ref err) = entry_res {
                    return Err(openbox_store::StateError::Corrupt(err.message.clone()));
                }
                Ok(())
            });
            match (tx, entry_res) {
                (_, Err(err)) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
                (Err(err), _) => Some(api_error_response(
                    &ApiError::bad_request(err.to_string()),
                    ctx.request_id,
                    ctx.instance,
                )),
                (Ok(_), Ok(entry)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"exclusion": entry}),
                    ctx.instance,
                )),
            }
        }
        "/api/v2/import/exclusions/delete" => {
            let source = str_field(payload, "source").to_owned();
            let external_id = str_field(payload, "external_id").to_owned();
            if source.is_empty() || external_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("source and external_id are required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let mut count = 0usize;
            match ctx.app.transact_state(|state| {
                count = remove_exclusion(state, &source, &external_id);
                Ok(())
            }) {
                Ok(_) => Some(json_response(
                    StatusCode::OK,
                    &json!({"removed": count > 0, "count": count}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::bad_request(err.to_string()),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/import/launchbox/preview" => {
            let xml_path = str_field(payload, "xml_path");
            if xml_path.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("xml_path is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !Path::new(xml_path).is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request(format!("LaunchBox XML not found: {xml_path}")),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let options = match extract_import_options(payload, None, None) {
                Ok(o) => o,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(err) => {
                    return Some(api_error_response(
                        &ApiError::state_unavailable(err.to_string()),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            match launchbox_import::preview_import(Path::new(xml_path), &state, &options) {
                Ok(report) => Some(json_response(StatusCode::OK, &report, ctx.instance)),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/import/launchbox/apply" => {
            let xml_path = str_field(payload, "xml_path");
            if xml_path.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("xml_path is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !Path::new(xml_path).is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request(format!("LaunchBox XML not found: {xml_path}")),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let has_plan_key = payload.contains_key("plan");
            let has_review_keys = payload.contains_key("preview_token")
                || payload.contains_key("source_digest")
                || payload.contains_key("state_revision");
            let supplied_plan = if has_plan_key {
                match payload.get("plan") {
                    Some(Value::Object(m))
                        if m.get("preview_token")
                            .and_then(Value::as_str)
                            .is_some_and(|s| !s.trim().is_empty()) =>
                    {
                        Some(Value::Object(m.clone()))
                    }
                    _ => {
                        return Some(api_error_response(
                            &ApiError::bad_request("A valid LaunchBox import plan is required."),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                None
            };
            let options = match extract_import_options(payload, supplied_plan.as_ref(), None) {
                Ok(o) => o,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let req_token = match optional_non_empty_str_field(payload, "preview_token", None) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let req_digest = match optional_non_empty_str_field(payload, "source_digest", None) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let req_revision = match optional_non_empty_str_field(payload, "state_revision", None) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            if supplied_plan.is_none()
                && has_review_keys
                && (req_token.is_none() || req_digest.is_none())
            {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "Compact LaunchBox apply requires both preview_token and source_digest.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let parsed = match launchbox_import::parse_launchbox_xml(Path::new(xml_path)) {
                Ok(p) => p,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let parsed_digest = parsed.get("source_digest").and_then(Value::as_str);
            if let Some(ref sp) = supplied_plan {
                if let Some(sp_digest) = sp.get("source_digest").and_then(Value::as_str)
                    && Some(sp_digest) != parsed_digest
                {
                    return Some(api_error_response(
                        &ApiError::conflict(
                            "LaunchBox XML changed since the preview; review it again.",
                        )
                        .with_code("LAUNCHBOX_STALE_PLAN"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some(ref sd) = req_digest
                    && Some(sd.as_str()) != parsed_digest
                {
                    return Some(api_error_response(
                        &ApiError::conflict(
                            "LaunchBox XML changed since the preview; review it again.",
                        )
                        .with_code("LAUNCHBOX_STALE_PLAN"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            } else if let Some(ref sd) = req_digest
                && Some(sd.as_str()) != parsed_digest
            {
                return Some(api_error_response(
                    &ApiError::conflict(
                        "LaunchBox XML changed since the preview; review it again.",
                    )
                    .with_code("LAUNCHBOX_STALE_PLAN"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let mut apply_res: Result<Value, ApiError> = Ok(Value::Null);
            let tx = ctx.app.transact_state(|state| {
                if let Some(ref sp) = supplied_plan {
                    if let Some(ref rev) = req_revision {
                        let canonical =
                            launchbox_import::build_import_plan(&parsed, state, &options);
                        if canonical.get("state_revision").and_then(Value::as_str)
                            != Some(rev.as_str())
                        {
                            apply_res = Err(ApiError::conflict(
                                "OpenBox library or exclusions changed since the LaunchBox preview; review it again.",
                            )
                            .with_code("LAUNCHBOX_STALE_PLAN"));
                            return Err(openbox_store::StateError::Corrupt(
                                "stale state_revision".into(),
                            ));
                        }
                    }
                    let token = req_token
                        .as_deref()
                        .or_else(|| sp.get("preview_token").and_then(Value::as_str));
                    apply_res = launchbox_import::apply_import_plan(
                        sp,
                        state,
                        token,
                        req_digest.as_deref().or(parsed_digest),
                        Some(&parsed),
                        &options,
                    );
                } else if has_review_keys {
                    apply_res = launchbox_import::apply_compact_import_plan(
                        &parsed,
                        state,
                        req_token.as_deref().unwrap_or(""),
                        req_digest.as_deref().unwrap_or(""),
                        req_revision.as_deref(),
                        &options,
                    );
                } else {
                    let canonical = launchbox_import::build_import_plan(&parsed, state, &options);
                    let token = canonical.get("preview_token").and_then(Value::as_str);
                    apply_res = launchbox_import::apply_import_plan(
                        &canonical,
                        state,
                        token,
                        parsed_digest,
                        None,
                        &options,
                    );
                }
                if let Err(ref err) = apply_res {
                    return Err(openbox_store::StateError::Corrupt(err.message.clone()));
                }
                Ok(())
            });
            match (tx, apply_res) {
                (_, Err(err)) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
                (Err(err), _) => Some(api_error_response(
                    &ApiError::bad_request(err.to_string()),
                    ctx.request_id,
                    ctx.instance,
                )),
                (Ok(_), Ok(counts)) => {
                    ctx.app.media_probe.clear_caches();
                    ctx.app.sse.broadcast_event(
                        "library.imported",
                        &json!({"source": "launchbox", "added": counts.get("added").and_then(Value::as_u64).unwrap_or(0)}),
                    );
                    Some(json_response(StatusCode::OK, &counts, ctx.instance))
                }
            }
        }
        "/api/v2/import/esde/preview" => {
            let xml_path = {
                let x = str_field(payload, "xml_path");
                if !x.is_empty() {
                    x
                } else {
                    str_field(payload, "gamelist")
                }
            };
            if xml_path.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("xml_path is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !Path::new(xml_path).is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request(format!("ES-DE gamelist not found: {xml_path}")),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let options = match extract_import_options(payload, None, Some("ESDE_INVALID_PLAN")) {
                Ok(o) => o,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let parsed = match esde_import::parse_gamelist(Path::new(xml_path)) {
                Ok(p) => p,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(err) => {
                    return Some(api_error_response(
                        &ApiError::state_unavailable(err.to_string()),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let plan = esde_import::build_import_plan(&parsed, &state, &options);
            Some(json_response(StatusCode::OK, &plan, ctx.instance))
        }
        "/api/v2/import/esde/apply" => {
            let xml_path = {
                let x = str_field(payload, "xml_path");
                if !x.is_empty() {
                    x
                } else {
                    str_field(payload, "gamelist")
                }
            };
            if xml_path.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("xml_path is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if !Path::new(xml_path).is_file() {
                return Some(api_error_response(
                    &ApiError::bad_request(format!("ES-DE gamelist not found: {xml_path}")),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let has_plan_key = payload.contains_key("plan");
            let has_review_keys = payload.contains_key("preview_token")
                || payload.contains_key("source_digest")
                || payload.contains_key("state_revision");
            let submitted = if has_plan_key {
                match payload.get("plan") {
                    Some(Value::Object(m))
                        if m.get("preview_token")
                            .and_then(Value::as_str)
                            .is_some_and(|s| !s.trim().is_empty()) =>
                    {
                        Some(Value::Object(m.clone()))
                    }
                    _ => {
                        return Some(api_error_response(
                            &ApiError::bad_request("A valid ES-DE import plan is required.")
                                .with_code("ESDE_INVALID_PLAN"),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                None
            };
            let options = match extract_import_options(
                payload,
                submitted.as_ref(),
                Some("ESDE_INVALID_PLAN"),
            ) {
                Ok(o) => o,
                Err(err) => {
                    return Some(api_error_response(&err, ctx.request_id, ctx.instance));
                }
            };
            let req_token = match optional_non_empty_str_field(
                payload,
                "preview_token",
                Some("ESDE_INVALID_PLAN"),
            ) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let req_digest = match optional_non_empty_str_field(
                payload,
                "source_digest",
                Some("ESDE_INVALID_PLAN"),
            ) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let req_revision = match optional_non_empty_str_field(
                payload,
                "state_revision",
                Some("ESDE_INVALID_PLAN"),
            ) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            if submitted.is_none()
                && has_review_keys
                && (req_token.is_none() || req_digest.is_none())
            {
                return Some(api_error_response(
                    &ApiError::bad_request(
                        "Compact ES-DE apply requires both preview_token and source_digest.",
                    )
                    .with_code("ESDE_INVALID_PLAN"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let parsed = match esde_import::parse_gamelist(Path::new(xml_path)) {
                Ok(p) => p,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let parsed_digest = parsed.get("source_digest").and_then(Value::as_str);
            if let Some(ref sp) = submitted {
                if let Some(sp_digest) = sp.get("source_digest").and_then(Value::as_str)
                    && Some(sp_digest) != parsed_digest
                {
                    return Some(api_error_response(
                        &ApiError::conflict(
                            "ES-DE gamelist changed since the preview; review it again.",
                        )
                        .with_code("ESDE_STALE_PLAN"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if let Some(ref sd) = req_digest
                    && Some(sd.as_str()) != parsed_digest
                {
                    return Some(api_error_response(
                        &ApiError::conflict(
                            "ES-DE gamelist changed since the preview; review it again.",
                        )
                        .with_code("ESDE_STALE_PLAN"),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            } else if let Some(ref sd) = req_digest
                && Some(sd.as_str()) != parsed_digest
            {
                return Some(api_error_response(
                    &ApiError::conflict(
                        "ES-DE gamelist changed since the preview; review it again.",
                    )
                    .with_code("ESDE_STALE_PLAN"),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let mut apply_res: Result<Value, ApiError> = Ok(Value::Null);
            let tx = ctx.app.transact_state(|state| {
                if let Some(ref sp) = submitted {
                    if let Some(ref rev) = req_revision {
                        let canonical = esde_import::build_import_plan(&parsed, state, &options);
                        if canonical.get("state_revision").and_then(Value::as_str)
                            != Some(rev.as_str())
                        {
                            apply_res = Err(ApiError::conflict(
                                "OpenBox library or exclusions changed since the ES-DE preview; review it again.",
                            )
                            .with_code("ESDE_STALE_PLAN"));
                            return Err(openbox_store::StateError::Corrupt(
                                "stale state_revision".into(),
                            ));
                        }
                    }
                    let token = req_token
                        .as_deref()
                        .or_else(|| sp.get("preview_token").and_then(Value::as_str));
                    apply_res = esde_import::apply_import_plan(
                        sp,
                        state,
                        token,
                        req_digest.as_deref().or(parsed_digest),
                        Some(&parsed),
                        &options,
                    );
                } else if has_review_keys {
                    apply_res = esde_import::apply_compact_import_plan(
                        &parsed,
                        state,
                        req_token.as_deref().unwrap_or(""),
                        req_digest.as_deref().unwrap_or(""),
                        req_revision.as_deref(),
                        &options,
                    );
                } else {
                    let canonical = esde_import::build_import_plan(&parsed, state, &options);
                    let token = canonical.get("preview_token").and_then(Value::as_str);
                    apply_res = esde_import::apply_import_plan(
                        &canonical,
                        state,
                        token,
                        parsed_digest,
                        None,
                        &options,
                    );
                }
                if let Err(ref err) = apply_res {
                    return Err(openbox_store::StateError::Corrupt(err.message.clone()));
                }
                Ok(())
            });
            match (tx, apply_res) {
                (_, Err(err)) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
                (Err(err), _) => Some(api_error_response(
                    &ApiError::bad_request(err.to_string()),
                    ctx.request_id,
                    ctx.instance,
                )),
                (Ok(_), Ok(counts)) => {
                    ctx.app.media_probe.clear_caches();
                    ctx.app.sse.broadcast_event(
                        "library.imported",
                        &json!({"source": "esde", "added": counts.get("added").and_then(Value::as_u64).unwrap_or(0)}),
                    );
                    Some(json_response(StatusCode::OK, &counts, ctx.instance))
                }
            }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// RH-111: numeric external ids key the same game as their string form instead of
    /// collapsing onto "".
    #[test]
    fn id_text_coerces_numbers_and_ignores_missing() {
        let numeric = json!({"steam_app_id": 367520, "lutris_id": 12});
        assert_eq!(id_text(&numeric, "steam_app_id"), "367520");
        assert_eq!(id_text(&numeric, "lutris_id"), "12");
        let text = json!({"steam_app_id": "367520"});
        assert_eq!(id_text(&text, "steam_app_id"), "367520");
        assert_eq!(id_text(&text, "gog_id"), "");
        assert_eq!(id_text(&json!({"gog_id": null}), "gog_id"), "");
    }

    #[tokio::test]
    async fn import_run_progress_relink_and_reset_end_to_end() {
        use axum::body::Body;
        use axum::http::Request;
        use http_body_util::BodyExt;
        use tower::ServiceExt;

        let dir = tempfile::tempdir().unwrap();
        let rom_dir = dir.path().join("roms");
        std::fs::create_dir_all(&rom_dir).unwrap();
        let rom = rom_dir.join("F-Zero.sfc");
        std::fs::write(&rom, b"snes").unwrap();

        let app = AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some("tok-101".to_owned()),
        );
        let mut init = openbox_core::default_state();
        init["settings"]["watch_folders"] = json!([rom_dir.to_string_lossy()]);
        init["games"] = json!([{
            "game_id": "g-old",
            "name": "Old Game",
            "platform": "SNES",
            "path": dir.path().join("gone.sfc").to_string_lossy(),
        }]);
        init["playlists"] = json!([{
            "name": "Favs",
            "type": "manual",
            "members": ["g-old"],
        }]);
        app.store.save(&init).unwrap();

        let media_dir = app.data_dir.join("media");
        std::fs::create_dir_all(&media_dir).unwrap();
        let cover = media_dir.join("cover.png");
        std::fs::write(&cover, b"png").unwrap();

        let router = crate::build_router(crate::HttpState::new(Arc::clone(&app), None));

        // Reset without confirm=true -> 400
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v2/library/reset")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "tok-101")
                    .header("Content-Type", "application/json")
                    .body(Body::from(r#"{"confirm":"true"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);

        // Reset with backup + delete_media + redo_imports -> 200
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v2/library/reset")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "tok-101")
                    .header("Content-Type", "application/json")
                    .body(Body::from(
                        r#"{"confirm":true,"create_backup":true,"delete_media":true,"redo_imports":true}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(body["ok"], json!(true));
        assert_eq!(body["removed"], json!(1));
        assert!(Path::new(body["backup_path"].as_str().unwrap()).is_file());
        assert_eq!(body["redo_started"], json!(true));
        assert_eq!(body["sources_queued"], json!([rom_dir.to_string_lossy()]));
        assert!(!cover.exists());

        // Poll /api/v2/import/progress until done
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let final_prog = loop {
            let p = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method("GET")
                        .uri("/api/v2/import/progress")
                        .header("Host", "127.0.0.1:8080")
                        .header("X-OpenBox-Token", "tok-101")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(p.status(), StatusCode::OK);
            let pb = p.into_body().collect().await.unwrap().to_bytes();
            let pv: Value = serde_json::from_slice(&pb).unwrap();
            if pv["active"] == json!(false) && pv["state"] == json!("succeeded") {
                break pv;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "import did not finish: {pv}"
            );
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        };
        assert_eq!(final_prog["added"], json!(1));
        let st = app.load_state_view().unwrap();
        assert_eq!(st["games"][0]["path"], json!(rom.to_string_lossy()));
        assert_eq!(st["playlists"][0]["members"], json!([]));

        // POST /api/v2/import/run returns 202
        let run_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v2/import/run")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "tok-101")
                    .header("Content-Type", "application/json")
                    .body(Body::from(
                        json!({"mode": "folder", "folder": rom_dir.to_string_lossy()}).to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(run_resp.status(), StatusCode::ACCEPTED);
        let rb = run_resp.into_body().collect().await.unwrap().to_bytes();
        let rv: Value = serde_json::from_slice(&rb).unwrap();
        assert_eq!(rv["ok"], json!(true));
        assert_eq!(rv["status"], json!("queued"));
        assert_eq!(rv["mode"], json!("folder"));
    }
}
