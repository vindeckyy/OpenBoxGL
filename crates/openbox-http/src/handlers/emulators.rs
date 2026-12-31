//! Emulator status, registry, settings, install/update/open/scan, netplay lobby, and highscores.
//! Mirrors `handlers/emulators.py`.

use std::collections::HashSet;
use std::path::Path;
use std::sync::Arc;

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_emulators::{
    build_emulators_map, emulators as emu_ops, list_scan_configs, load_adapters, load_definitions,
    load_registry, save_scan_config, scan_folder, settings as emu_settings,
};
use openbox_imports::detect_dependencies;
use openbox_plugins::host::{
    installed_enabled_plugin, plugin_effective_values, plugin_emulator_sections,
    plugin_section_key, validate_plugin_settings,
};
use serde_json::{Map, Value, json};

use crate::handlers::shared::{RequestCtx, bool_field, str_field};
use crate::middleware::{api_error_response, json_response, state_error_response};

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    match ctx.path {
        "/api/v2/emulators" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            let emu_map = build_emulators_map(&adapters);
            let skip_checks: HashSet<String> = state
                .get("settings")
                .and_then(|s| s.get("emulator_update_checks"))
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|v| v.as_str().map(|s| s.trim().to_owned()))
                        .collect()
                })
                .unwrap_or_default();
            let mut list = emu_ops::emulator_status(&adapters);
            for item in &mut list {
                let app_id = item["app_id"].as_str().unwrap_or("").to_owned();
                let skipped = skip_checks.contains(&app_id);
                item["update_checked"] = Value::Bool(!skipped);
                item["skip_update_check"] = Value::Bool(skipped);
                item["version"] = Value::String(String::new());
                item["latest_version"] = Value::String(String::new());
                item["update_available"] = Value::Bool(false);
                if item["installed"].as_bool().unwrap_or(false) && !skipped {
                    let native = emu_map
                        .get(&app_id)
                        .and_then(|e| e.get("native"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let probe = emu_settings::version_probe(&app_id, native);
                    item["version"] = probe["version"].clone();
                    item["latest_version"] = probe["latest_version"].clone();
                    item["update_available"] = probe["update_available"].clone();
                }
                let job_upd = ctx.app.jobs.snapshot(&format!("update:{app_id}"));
                let job_inst = ctx.app.jobs.snapshot(&format!("emulator-install:{app_id}"));
                // RH-41: prefer an active job, otherwise the most recently updated snapshot,
                // so a completed update never permanently shadows a later install.
                let is_non_empty = |v: &Value| v.as_object().is_some_and(|o| !o.is_empty());
                let is_active = |v: &Value| {
                    matches!(
                        v.get("state").and_then(Value::as_str),
                        Some("queued" | "running" | "cancelling")
                    )
                };
                fn updated_at(v: &Value) -> &str {
                    v.get("updated_at")
                        .or_else(|| v.get("finished_at"))
                        .or_else(|| v.get("created_at"))
                        .and_then(Value::as_str)
                        .unwrap_or("")
                }
                item["job"] = match (is_non_empty(&job_upd), is_non_empty(&job_inst)) {
                    (true, true) => {
                        if is_active(&job_upd) && !is_active(&job_inst) {
                            job_upd
                        } else if (is_active(&job_inst) && !is_active(&job_upd))
                            || updated_at(&job_inst) > updated_at(&job_upd)
                        {
                            job_inst
                        } else {
                            job_upd
                        }
                    }
                    (true, false) => job_upd,
                    (false, true) => job_inst,
                    (false, false) => Value::Null,
                };
            }
            Some(json_response(
                StatusCode::OK,
                &json!({
                    "emulators": list,
                    "install_all": ctx.app.jobs.snapshot("emulator-install-all"),
                    "update_all": ctx.app.jobs.snapshot("emulator-update-all"),
                }),
                ctx.instance,
            ))
        }
        "/api/v2/emulators/recommend" => {
            let platform = ctx.query_first("platform").unwrap_or_default();
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            let recs = emu_ops::recommendations_for_platform(&adapters, &platform);
            Some(json_response(
                StatusCode::OK,
                &json!({"recommendations": recs}),
                ctx.instance,
            ))
        }
        "/api/v2/emulators/dependencies" => {
            let name = ctx.query_first("name").unwrap_or_default();
            Some(json_response(
                StatusCode::OK,
                &detect_dependencies(&name, None),
                ctx.instance,
            ))
        }
        "/api/v2/emulators/definitions" => {
            let defs = load_definitions(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            Some(json_response(
                StatusCode::OK,
                &json!({"definitions": defs}),
                ctx.instance,
            ))
        }
        "/api/v2/emulators/scan-configs" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            Some(json_response(
                StatusCode::OK,
                &json!({"configs": list_scan_configs(&state)}),
                ctx.instance,
            ))
        }
        "/api/v2/emulators/registry" => {
            let health = ctx.query_first("health").is_some_and(|v| {
                matches!(v.to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
            });
            let reg = load_registry(&ctx.app.root_dir, Some(&ctx.app.data_dir), health);
            Some(json_response(StatusCode::OK, &reg, ctx.instance))
        }
        "/api/v2/emulators/settings" => {
            let state = match ctx.app.load_state_view() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            let emu_map = build_emulators_map(&adapters);
            let schemas = emu_settings::settings_schemas();
            let skip_checks: HashSet<String> = state
                .get("settings")
                .and_then(|s| s.get("emulator_update_checks"))
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|v| v.as_str().map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();
            let mut entries = Vec::new();
            if let Some(schema_map) = schemas.as_object() {
                for (emulator_id, schema) in schema_map {
                    let app_id = emu_settings::app_id_for_canonical(emulator_id);
                    let native = emu_map
                        .get(app_id)
                        .and_then(|e| e.get("native"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let stored = state
                        .get("emulator_settings")
                        .and_then(|e| e.get(emulator_id))
                        .and_then(Value::as_object);
                    let platforms = stored
                        .and_then(|o| o.get("platforms"))
                        .cloned()
                        .filter(Value::is_object)
                        .unwrap_or_else(|| json!({}));
                    entries.push(json!({
                        "emulator_id": emulator_id,
                        "app_id": app_id,
                        "label": schema["label"],
                        "managed": emu_settings::is_managed(&state, emulator_id),
                        "schema": schema,
                        "global": emu_settings::effective_values(&state, emulator_id, ""),
                        "platforms": platforms,
                        "skip_update_check": skip_checks.contains(app_id),
                        "version": emu_settings::version_probe(app_id, native),
                    }));
                }
            }
            let plugins_dir = ctx.app.data_dir.join("plugins");
            let plugins: Vec<Value> = plugin_emulator_sections(&state, &plugins_dir)
                .into_iter()
                .map(|section| {
                    let eff = plugin_effective_values(&section, "");
                    let mut obj = section.as_object().cloned().unwrap_or_default();
                    obj.insert("effective_global".into(), Value::Object(eff));
                    Value::Object(obj)
                })
                .collect();
            Some(json_response(
                StatusCode::OK,
                &json!({"emulators": entries, "plugins": plugins}),
                ctx.instance,
            ))
        }
        _ => None,
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/emulators/settings" => {
            let plugin_id = str_field(payload, "plugin_id");
            if !plugin_id.is_empty() {
                let emulator_id = str_field(payload, "emulator_id");
                let platform = str_field(payload, "platform");
                if platform.len() > 80 {
                    return Some(api_error_response(
                        &ApiError::bad_request("Platform must be 80 characters or fewer."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let plugins_dir = ctx.app.data_dir.join("plugins");
                let manifest = match installed_enabled_plugin(&plugins_dir, plugin_id) {
                    Ok((_, m)) => m,
                    Err(e) => {
                        return Some(api_error_response(
                            &ApiError::bad_request(e.to_string()),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                };
                let decl = manifest
                    .get("capabilities")
                    .and_then(|c| c.get("emulator_settings"))
                    .and_then(Value::as_array)
                    .and_then(|arr| {
                        arr.iter().find(|d| {
                            d.get("emulator_id").and_then(Value::as_str) == Some(emulator_id)
                        })
                    })
                    .cloned();
                let Some(declaration) = decl else {
                    return Some(api_error_response(
                        &ApiError::bad_request("Plugin does not declare this emulator."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                };
                let scopes: Vec<&str> = declaration
                    .get("scopes")
                    .and_then(Value::as_array)
                    .map(|a| a.iter().filter_map(Value::as_str).collect())
                    .unwrap_or_default();
                if !platform.is_empty() && !scopes.contains(&"platform") {
                    return Some(api_error_response(
                        &ApiError::bad_request(
                            "This plugin does not support per-platform settings.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                if platform.is_empty() && !scopes.contains(&"global") {
                    return Some(api_error_response(
                        &ApiError::bad_request("This plugin only supports per-platform settings."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let values = payload
                    .get("values")
                    .cloned()
                    .filter(|v| !v.is_null())
                    .unwrap_or_else(|| json!({}));
                if !values.is_object() {
                    return Some(api_error_response(
                        &ApiError::bad_request("values must be an object."),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
                let clean = match validate_plugin_settings(declaration.get("schema"), &values) {
                    Ok(c) => c,
                    Err(e) => {
                        return Some(api_error_response(
                            &ApiError::bad_request(e.to_string()),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                };
                let key = plugin_section_key(plugin_id, emulator_id);
                let managed = payload.get("managed").and_then(Value::as_bool);
                let reset = bool_field(payload, "reset");
                let pid_owned = plugin_id.to_owned();
                let emu_owned = emulator_id.to_owned();
                let plat_owned = platform.to_owned();
                let key_owned = key.clone();
                return match ctx.app.transact_state(move |st| {
                    let Some(root) = st.as_object_mut() else {
                        return Ok(json!({}));
                    };
                    let es = root
                        .entry("emulator_settings")
                        .or_insert_with(|| Value::Object(Map::new()));
                    if !es.is_object() {
                        *es = Value::Object(Map::new());
                    }
                    let Some(es_map) = es.as_object_mut() else {
                        return Ok(json!({}));
                    };
                    let entry_val = es_map
                        .entry(&key_owned)
                        .or_insert_with(|| Value::Object(Map::new()));
                    if !entry_val.is_object() {
                        *entry_val = Value::Object(Map::new());
                    }
                    if let Some(entry) = entry_val.as_object_mut() {
                        if let Some(m) = managed {
                            entry.insert("managed".into(), Value::Bool(m));
                        }
                        if reset {
                            if !plat_owned.is_empty() {
                                if let Some(plats) =
                                    entry.get_mut("platforms").and_then(Value::as_object_mut)
                                {
                                    plats.remove(&plat_owned);
                                }
                            } else {
                                entry.remove("platforms");
                                entry.remove("global");
                            }
                        } else if !plat_owned.is_empty() {
                            let plats_val = entry
                                .entry("platforms")
                                .or_insert_with(|| Value::Object(Map::new()));
                            if !plats_val.is_object() {
                                *plats_val = Value::Object(Map::new());
                            }
                            if let Some(plats) = plats_val.as_object_mut() {
                                plats.insert(plat_owned.clone(), Value::Object(clean));
                            }
                        } else {
                            entry.insert("global".into(), Value::Object(clean));
                        }
                        Ok(json!({
                            "plugin_id": pid_owned,
                            "emulator_id": emu_owned,
                            "key": key_owned,
                            "managed": entry.get("managed").and_then(Value::as_bool).unwrap_or(false),
                            "global": entry.get("global").cloned().unwrap_or_else(|| json!({})),
                            "platforms": entry.get("platforms").cloned().unwrap_or_else(|| json!({})),
                        }))
                    } else {
                        Ok(json!({}))
                    }
                }) {
                    Ok((_, res)) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                    Err(e) => Some(state_error_response(&e, ctx.request_id, ctx.instance)),
                };
            }
            let emu_raw = str_field(payload, "emulator_id");
            let emulator_id = match emu_settings::canonical_emulator_id(emu_raw) {
                Ok(c) => c,
                Err(err) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(err),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let platform = str_field(payload, "platform");
            if platform.len() > 80 {
                return Some(api_error_response(
                    &ApiError::bad_request("Platform must be 80 characters or fewer."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            // Only touch stored values when the caller actually sent them:
            // toggling `managed`/`skip_update_check` used to arrive with no
            // `values` and overwrite the whole `global` block with `{}`.
            let writes_values = payload.get("values").is_some_and(|v| !v.is_null());
            let clean = if writes_values {
                match emu_settings::normalize_values(emulator_id, payload.get("values")) {
                    Ok(c) => c,
                    Err(err) => {
                        return Some(api_error_response(
                            &ApiError::bad_request(err),
                            ctx.request_id,
                            ctx.instance,
                        ));
                    }
                }
            } else {
                Map::new()
            };
            let managed = payload.get("managed").and_then(Value::as_bool);
            let reset = bool_field(payload, "reset");
            let skip_update = payload.get("skip_update_check").and_then(Value::as_bool);
            let app_id = emu_settings::app_id_for_canonical(emulator_id).to_owned();
            let plat_owned = platform.to_owned();

            match ctx.app.transact_state(move |st| {
                if let Some(skip) = skip_update
                    && !app_id.is_empty()
                    && let Some(settings) = st.get_mut("settings").and_then(Value::as_object_mut)
                {
                    let arr = settings
                        .entry("emulator_update_checks")
                        .or_insert_with(|| Value::Array(Vec::new()));
                    if let Some(list) = arr.as_array_mut() {
                        if skip {
                            if !list.iter().any(|v| v.as_str() == Some(app_id.as_str())) {
                                list.push(Value::String(app_id.clone()));
                            }
                        } else {
                            list.retain(|v| v.as_str() != Some(app_id.as_str()));
                        }
                    }
                }
                let Some(root) = st.as_object_mut() else {
                    return Ok(json!({}));
                };
                let emu_val = root
                    .entry("emulator_settings")
                    .or_insert_with(|| Value::Object(Map::new()));
                if !emu_val.is_object() {
                    *emu_val = Value::Object(Map::new());
                }
                let Some(emu_settings_map) = emu_val.as_object_mut() else {
                    return Ok(json!({}));
                };
                let entry_val = emu_settings_map
                    .entry(emulator_id)
                    .or_insert_with(|| Value::Object(Map::new()));
                if !entry_val.is_object() {
                    *entry_val = Value::Object(Map::new());
                }
                let platforms_out = if let Some(entry) = entry_val.as_object_mut() {
                    if let Some(m) = managed {
                        entry.insert("managed".into(), Value::Bool(m));
                    }
                    if reset {
                        if !plat_owned.is_empty() {
                            if let Some(plats) =
                                entry.get_mut("platforms").and_then(Value::as_object_mut)
                            {
                                plats.remove(&plat_owned);
                            }
                        } else {
                            // A global reset must clear the global block too;
                            // it only dropped `platforms`, so stored global
                            // values survived the reset.
                            entry.remove("platforms");
                            entry.remove("global");
                        }
                    } else if !writes_values {
                        // Nothing to write: a `managed` toggle leaves values be.
                    } else if !plat_owned.is_empty() {
                        let plats_val = entry
                            .entry("platforms")
                            .or_insert_with(|| Value::Object(Map::new()));
                        if !plats_val.is_object() {
                            *plats_val = Value::Object(Map::new());
                        }
                        if let Some(plats) = plats_val.as_object_mut() {
                            plats.insert(plat_owned.clone(), Value::Object(clean));
                        }
                    } else {
                        entry.insert("global".into(), Value::Object(clean));
                    }
                    entry.get("platforms").cloned().unwrap_or_else(|| json!({}))
                } else {
                    json!({})
                };
                Ok(json!({
                    "emulator_id": emulator_id,
                    "managed": emu_settings::is_managed(st, emulator_id),
                    "global": emu_settings::effective_values(st, emulator_id, ""),
                    "platforms": platforms_out,
                }))
            }) {
                Ok((_, res)) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(e) => Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/emulators/open" => {
            let app_id = str_field(payload, "app_id");
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            match emu_ops::launch_emulator(&adapters, app_id) {
                Ok(res) => Some(json_response(StatusCode::OK, &res, ctx.instance)),
                Err(err) => Some(api_error_response(
                    &ApiError::bad_request(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/emulators/install" => {
            let app_id = str_field(payload, "app_id").trim().to_owned();
            if app_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("An emulator app_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if let Ok(st) = ctx.app.load_state_view()
                && st
                    .get("settings")
                    .and_then(|s| s.get("emulator_update_checks"))
                    .and_then(Value::as_array)
                    .is_some_and(|arr| arr.iter().any(|v| v.as_str() == Some(app_id.as_str())))
            {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({
                        "state": "skipped",
                        "reason": "Update checks are disabled for this emulator.",
                    }),
                    ctx.instance,
                ));
            }
            let app = Arc::clone(&ctx.app);
            let app_id_job = app_id.clone();
            match ctx.app.jobs.submit(
                &format!("emulator-install:{app_id}"),
                false,
                Some("emulator.install"),
                Some(&json!({"app_id": app_id})),
                move |_jctx| {
                    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
                    let profiles = emu_ops::install_emulator(&adapters, &app_id_job)?;
                    let canonical = emu_settings::canonical_emulator_id(&app_id_job);
                    let _ = app.transact_state(|st| {
                        if let Some(p) = st.get_mut("profiles").and_then(Value::as_object_mut) {
                            for (k, v) in profiles {
                                p.entry(k).or_insert(v);
                            }
                        }
                        if let Ok(cid) = canonical.as_deref()
                            && let Some(root) = st.as_object_mut()
                        {
                            let es = root
                                .entry("emulator_settings".to_owned())
                                .or_insert_with(|| Value::Object(Map::new()));
                            if let Some(esm) = es.as_object_mut() {
                                let entry = esm
                                    .entry(cid.to_owned())
                                    .or_insert_with(|| Value::Object(Map::new()));
                                if let Some(em) = entry.as_object_mut() {
                                    em.insert("managed".into(), Value::Bool(true));
                                }
                            }
                        }
                        Ok(())
                    });
                    Ok(json!({"installed": app_id_job}))
                },
            ) {
                Ok(job) => Some(json_response(
                    StatusCode::ACCEPTED,
                    &json!({"state": "queued", "job_id": job["job_id"]}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::job_state_conflict(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/emulators/install-all" => {
            let app = Arc::clone(&ctx.app);
            match ctx.app.jobs.submit(
                "emulator-install-all",
                false,
                Some("emulator.install"),
                None,
                move |_jctx| {
                    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
                    let status = emu_ops::emulator_status(&adapters);
                    let mut installed = Vec::new();
                    let mut installed_ids: Vec<String> = Vec::new();
                    let mut errors = Vec::new();
                    for item in status {
                        if item["installed"].as_bool().unwrap_or(false) {
                            continue;
                        }
                        let aid = item["app_id"].as_str().unwrap_or("");
                        match emu_ops::install_emulator(&adapters, aid) {
                            Ok(new_profiles) => {
                                installed.push(item["name"].clone());
                                installed_ids.push(aid.to_owned());
                                let _ = app.transact_state(|st| {
                                    if let Some(p) =
                                        st.get_mut("profiles").and_then(Value::as_object_mut)
                                    {
                                        for (k, v) in new_profiles {
                                            p.entry(k).or_insert(v);
                                        }
                                    }
                                    Ok(())
                                });
                            }
                            Err(e) => errors.push(Value::String(format!(
                                "{}: {e}",
                                item["name"].as_str().unwrap_or(aid)
                            ))),
                        }
                    }
                    // A successful bulk install adopts those emulators, exactly
                    // like the single-install route; the canonical id is what
                    // `emulator_settings` is keyed by, never the flatpak id.
                    if !installed_ids.is_empty() {
                        let _ = app.transact_state(move |state| {
                            let Some(root) = state.as_object_mut() else {
                                return Ok(());
                            };
                            let settings = root
                                .entry("emulator_settings")
                                .or_insert_with(|| Value::Object(Map::new()));
                            if !settings.is_object() {
                                *settings = Value::Object(Map::new());
                            }
                            if let Some(map) = settings.as_object_mut() {
                                for canonical in ["mame", "retroarch"] {
                                    let app_id = emu_settings::app_id_for_canonical(canonical);
                                    if !installed_ids.iter().any(|id| id == app_id) {
                                        continue;
                                    }
                                    let entry = map
                                        .entry(canonical.to_owned())
                                        .or_insert_with(|| Value::Object(Map::new()));
                                    if !entry.is_object() {
                                        *entry = Value::Object(Map::new());
                                    }
                                    if let Some(obj) = entry.as_object_mut() {
                                        obj.insert("managed".into(), Value::Bool(true));
                                    }
                                }
                            }
                            Ok(())
                        });
                    }
                    Ok(json!({"installed": installed, "errors": errors}))
                },
            ) {
                Ok(job) => Some(json_response(
                    StatusCode::ACCEPTED,
                    &json!({"state": "queued", "job_id": job["job_id"]}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::job_state_conflict(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/emulators/update" => {
            let app_id = str_field(payload, "app_id").trim().to_owned();
            if app_id.is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("An emulator app_id is required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            if let Ok(st) = ctx.app.load_state_view()
                && st
                    .get("settings")
                    .and_then(|s| s.get("emulator_update_checks"))
                    .and_then(Value::as_array)
                    .is_some_and(|arr| arr.iter().any(|v| v.as_str() == Some(app_id.as_str())))
            {
                return Some(json_response(
                    StatusCode::OK,
                    &json!({
                        "state": "skipped",
                        "reason": "Update checks are disabled for this emulator.",
                    }),
                    ctx.instance,
                ));
            }
            let app = Arc::clone(&ctx.app);
            match ctx.app.jobs.submit(
                &format!("update:{app_id}"),
                false,
                Some("emulator.update"),
                Some(&json!({"app_id": app_id})),
                move |_jctx| {
                    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
                    emu_ops::update_emulator(&adapters, &app_id)
                },
            ) {
                Ok(job) => Some(json_response(
                    StatusCode::ACCEPTED,
                    &json!({"state": "queued", "job_id": job["job_id"]}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::job_state_conflict(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/emulators/update-all" => {
            let app = Arc::clone(&ctx.app);
            match ctx.app.jobs.submit(
                "emulator-update-all",
                false,
                Some("emulator.update"),
                None,
                move |_jctx| {
                    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
                    let skip: HashSet<String> = app
                        .load_state_view()
                        .ok()
                        .and_then(|st| {
                            st.get("settings")
                                .and_then(|s| s.get("emulator_update_checks"))
                                .and_then(Value::as_array)
                                .map(|arr| {
                                    arr.iter()
                                        .filter_map(Value::as_str)
                                        .map(str::to_owned)
                                        .collect()
                                })
                        })
                        .unwrap_or_default();
                    let status = emu_ops::emulator_status(&adapters);
                    let mut updated = Vec::new();
                    let mut errors = Vec::new();
                    for item in status {
                        if item["mode"].as_str() != Some("flatpak") {
                            continue;
                        }
                        let aid = item["app_id"].as_str().unwrap_or("");
                        if skip.contains(aid) {
                            continue;
                        }
                        match emu_ops::update_emulator(&adapters, aid) {
                            Ok(_) => updated.push(item["name"].clone()),
                            Err(e) => errors.push(Value::String(format!(
                                "{}: {e}",
                                item["name"].as_str().unwrap_or(aid)
                            ))),
                        }
                    }
                    Ok(json!({"updated": updated, "errors": errors}))
                },
            ) {
                Ok(job) => Some(json_response(
                    StatusCode::ACCEPTED,
                    &json!({"state": "queued", "job_id": job["job_id"]}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::job_state_conflict(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        "/api/v2/emulators/scan-configs" => {
            let folder = str_field(payload, "folder").to_owned();
            let emulator_id = str_field(payload, "emulator_id").to_owned();
            let auto_update = bool_field(payload, "auto_update");
            // Validate before taking the cross-process `library.json` lock: a bad
            // request must not stall every other writer (`handlers/emulators.py:371-375`)
            // (RH-108).
            if folder.trim().is_empty() || emulator_id.trim().is_empty() {
                return Some(api_error_response(
                    &ApiError::bad_request("Folder and emulator id are required."),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            // Handler validation aborts the transaction with `Corrupt`; the typed
            // message travels beside it so only real store failures become 409/503.
            let mut save_error: Option<String> = None;
            let error_slot = &mut save_error;
            match ctx.app.transact_state(move |st| {
                match save_scan_config(st, &folder, &emulator_id, auto_update) {
                    Ok(entry) => Ok(entry),
                    Err(message) => {
                        *error_slot = Some(message);
                        Err(openbox_store::StateError::Corrupt("scan config".into()))
                    }
                }
            }) {
                Ok((_, entry)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"config": entry}),
                    ctx.instance,
                )),
                Err(err) => match save_error {
                    Some(message) => Some(api_error_response(
                        &ApiError::bad_request(message),
                        ctx.request_id,
                        ctx.instance,
                    )),
                    None => Some(state_error_response(&err, ctx.request_id, ctx.instance)),
                },
            }
        }
        "/api/v2/emulators/scan" => {
            let folder = str_field(payload, "folder");
            let emulator_id = str_field(payload, "emulator_id");
            let recursive = payload
                .get("recursive")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            let scanned = match scan_folder(
                Path::new(folder),
                &adapters,
                if emulator_id.is_empty() {
                    None
                } else {
                    Some(emulator_id)
                },
                recursive,
            ) {
                Ok(g) => g,
                Err(err) => {
                    return Some(api_error_response(
                        &ApiError::bad_request(err),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let found = scanned.len();
            match openbox_imports::state_imports::merge_imported_games(&ctx.app, scanned, |g| {
                let p = g
                    .get("path")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                let plat = g
                    .get("platform")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                vec!["emulator_scan".into(), plat, p]
            }) {
                Ok((added, _)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"found": found, "added": added}),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        _ => None,
    }
}
