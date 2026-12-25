//! Quick Resume v2 + host routes (`handlers/resume.py`).

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_emulators::defs::{effective_launch_inputs, load_adapters, resolve_launch};
use openbox_emulators::resume::{
    ResumeRequest, arm_resume_launch, discard_resume_state, extra_args_delta, resume_status,
    validate_resume_slot,
};
use openbox_emulators::start_game_with_extra_args;
use serde_json::{Map, Value, json};

use crate::handlers::projection::find_game_index_in_state;
use crate::handlers::shared::{RequestCtx, bool_field};
use crate::middleware::{api_error_response, json_response, state_error_response};

fn game_from_query(state: &Value, ctx: &RequestCtx<'_>) -> Result<(usize, Value), ApiError> {
    let mut payload = Map::new();
    if let Some(gid) = ctx.query_first("game_id").filter(|s| !s.is_empty()) {
        payload.insert("game_id".into(), Value::String(gid));
    }
    if let Some(id) = ctx.query_first("id").filter(|s| !s.is_empty()) {
        if let Ok(n) = id.parse::<i64>() {
            payload.insert("id".into(), json!(n));
        } else {
            payload.insert("id".into(), Value::String(id));
        }
    }
    let idx = find_game_index_in_state(state, &payload)
        .map_err(|_| ApiError::new(400, "GAME_NOT_FOUND", "Game not found."))?;
    let game = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|a| a.get(idx))
        .cloned()
        .ok_or_else(|| ApiError::new(400, "GAME_NOT_FOUND", "Game not found."))?;
    Ok((idx, game))
}

fn game_from_payload(
    state: &Value,
    payload: &Map<String, Value>,
) -> Result<(usize, Value), ApiError> {
    let idx = find_game_index_in_state(state, payload)
        .map_err(|_| ApiError::new(400, "GAME_NOT_FOUND", "Game not found."))?;
    let game = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|a| a.get(idx))
        .cloned()
        .ok_or_else(|| ApiError::new(400, "GAME_NOT_FOUND", "Game not found."))?;
    Ok((idx, game))
}

fn parse_expected_capture_id(payload: &Map<String, Value>) -> Result<Option<String>, ApiError> {
    match payload.get("expected_capture_id") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                Ok(None)
            } else {
                Ok(Some(trimmed.to_owned()))
            }
        }
        Some(_) => Err(ApiError::new(
            400,
            "RESUME_CAPTURE_ID_INVALID",
            "expected_capture_id must be a string.",
        )),
    }
}

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    if ctx.path != "/api/v2/resume/status" {
        return None;
    }
    let state = match ctx.app.load_state() {
        Ok(s) => s,
        Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
    };
    let (_, game) = match game_from_query(&state, ctx) {
        Ok(pair) => pair,
        Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
    };
    let settings = state
        .get("settings")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let profiles = state
        .get("profiles")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
    let status = resume_status(&game, &settings, &profiles, &adapters, &ctx.app.data_dir);
    Some(json_response(StatusCode::OK, &status, ctx.instance))
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/resume" | "/api/host/resume" => {
            let expected_capture_id = match parse_expected_capture_id(payload) {
                Ok(v) => v,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let (idx, game) = match game_from_payload(&state, payload) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let stable_id = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();

            // Check active session conflict before staging any resume files.
            if !stable_id.is_empty() {
                let reg = ctx.app.registry.lock();
                if reg.running.values().any(|s| {
                    s.get("stable_game_id").and_then(Value::as_str) == Some(stable_id.as_str())
                }) {
                    return Some(api_error_response(
                        &ApiError::new(
                            409,
                            "LAUNCH_ALREADY_ACTIVE",
                            "This game is already running.",
                        ),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            }

            let settings = state
                .get("settings")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let profiles = state
                .get("profiles")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let adapters = load_adapters(&ctx.app.root_dir, Some(&ctx.app.data_dir));
            let allow_stale = bool_field(payload, "allow_stale");

            // Check disabled / missing-path upfront before resolving launch plan.
            if !settings
                .get("quick_resume_enabled")
                .and_then(Value::as_bool)
                .unwrap_or(true)
            {
                return Some(api_error_response(
                    &ApiError::new(
                        400,
                        "QUICK_RESUME_DISABLED",
                        "Quick Resume is disabled in Settings.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                ));
            }
            let (eff_game, eff_profiles, _) = effective_launch_inputs(&game, &profiles, &settings);
            let plan = match resolve_launch(
                &eff_game,
                &eff_profiles,
                &adapters,
                &ctx.app.data_dir,
                Some(&state),
            ) {
                Ok(p) => p,
                Err(msg) => {
                    return Some(api_error_response(
                        &ApiError::new(400, "RESUME_PATH_MISSING", msg),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };

            let armed = match arm_resume_launch(
                &plan,
                &eff_game,
                &settings,
                Some(&state),
                &ctx.app.data_dir,
                "",
                ResumeRequest::Latest {
                    expected_capture_id,
                    allow_stale,
                },
            ) {
                Ok(res) => res,
                Err(err) => {
                    return Some(api_error_response(
                        &err.into_api_error(),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };

            let state_file = armed.state_file.clone().unwrap_or_default();
            let capture_id = armed.capture_id.clone().unwrap_or_default();
            let extra_args = extra_args_delta(&plan.args, &armed.args);
            match start_game_with_extra_args(&ctx.app, idx, &stable_id, &extra_args) {
                Ok(entry) => Some(json_response(
                    StatusCode::OK,
                    &json!({
                        "ok": true,
                        "resumed_from_state": true,
                        "launch_id": entry.get("launch_id").and_then(Value::as_str).unwrap_or(""),
                        "state_file": state_file,
                        "capture_id": capture_id,
                    }),
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            }
        }
        "/api/v2/resume/slot" => {
            let slot_raw = payload
                .get("slot")
                .map(|v| match v {
                    Value::Null => None,
                    Value::String(s) => Some(s.as_str()),
                    _ => Some(""),
                })
                .unwrap_or(None);
            let slot = match validate_resume_slot(slot_raw) {
                Ok(s) => s,
                Err(err) => {
                    return Some(api_error_response(
                        &ApiError::new(400, "RESUME_SLOT_INVALID", err),
                        ctx.request_id,
                        ctx.instance,
                    ));
                }
            };
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let (_, game) = match game_from_payload(&state, payload) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            let gid = game
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let payload_c = payload.clone();
            let slot_c = slot.clone();
            if let Err(e) = ctx.app.transact_state(move |st| {
                if let Ok(idx) = find_game_index_in_state(st, &payload_c)
                    && let Some(target) = st
                        .get_mut("games")
                        .and_then(Value::as_array_mut)
                        .and_then(|a| a.get_mut(idx))
                        .and_then(Value::as_object_mut)
                {
                    if slot_c.is_empty() {
                        target.remove("resume_slot");
                    } else {
                        target.insert("resume_slot".into(), Value::String(slot_c));
                    }
                }
                Ok(())
            }) {
                return Some(state_error_response(&e, ctx.request_id, ctx.instance));
            }
            ctx.app.invalidate_caches();
            Some(json_response(
                StatusCode::OK,
                &json!({"ok": true, "game_id": gid, "slot": slot}),
                ctx.instance,
            ))
        }
        "/api/v2/resume/discard" => {
            let state = match ctx.app.load_state() {
                Ok(s) => s,
                Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            };
            let (_, game) = match game_from_payload(&state, payload) {
                Ok(pair) => pair,
                Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
            };
            match discard_resume_state(&game, &ctx.app.data_dir) {
                Ok(true) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "discarded": true}),
                    ctx.instance,
                )),
                Ok(false) => Some(api_error_response(
                    &ApiError::new(
                        404,
                        "RESUME_STATE_MISSING",
                        "No captured state exists for this game.",
                    ),
                    ctx.request_id,
                    ctx.instance,
                )),
                Err(err) => Some(api_error_response(
                    &ApiError::bad_request(err),
                    ctx.request_id,
                    ctx.instance,
                )),
            }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::sync::Arc;

    use axum::body::Body;
    use axum::http::{Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use openbox_emulators::defs::load_adapters;
    use openbox_emulators::resume::{
        GENERATIONS_DIRNAME, MOMENTS_DIRNAME, STATE_META, emulator_fingerprint, state_dir_for,
    };
    use openbox_runtime::AppState;
    use serde_json::{Value, json};
    use sha2::{Digest, Sha256};
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    fn make_fake_ra_def(root_dir: &Path, exe: &Path, template: &str) {
        let defs_dir = root_dir.join("emulator_defs");
        fs::create_dir_all(&defs_dir).unwrap();
        let yaml = format!(
            concat!(
                "schema_version: 2\n",
                "adapter_id: test-ra\n",
                "emulator_id: org.libretro.RetroArch\n",
                "label: RetroArch\n",
                "platform: SNES\n",
                "extensions: [sfc]\n",
                "native_exe: \"{}\"\n",
                "native_exe_windows: \"{}\"\n",
                "native_exe_macos: \"{}\"\n",
                "flatpak_app_id: \"\"\n",
                "retroarch_core: snes9x_libretro.so\n",
                "startup_args: [\"-L\", \"{{retroarch_core}}\", \"{{path}}\"]\n",
                "recommended: true\n",
                "priority: 10\n",
                "executable_patterns: []\n",
                "state:\n",
                "  kind: retroarch\n",
                "  template: \"{}\"\n",
                "  capture: \"--appendconfig {{state_config}}\"\n",
                "  glob: \"*.state*\"\n",
            ),
            exe.to_string_lossy().replace('\\', "\\\\"),
            exe.to_string_lossy().replace('\\', "\\\\"),
            exe.to_string_lossy().replace('\\', "\\\\"),
            template
        );
        fs::write(defs_dir.join("test-ra.yaml"), yaml).unwrap();
    }

    fn setup_http(dir: &Path, template: &str) -> (axum::Router, Arc<AppState>, PathBuf, String) {
        fs::write(dir.join("index.html"), "<!doctype html>").unwrap();
        let exe = dir.join("fake_emu");
        let spawn_marker = dir.join("spawned.txt");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::write(
                &exe,
                format!(
                    "#!/bin/sh\necho \"$*\" >> {:?}\nexit 0\n",
                    spawn_marker.to_string_lossy()
                ),
            )
            .unwrap();
            fs::set_permissions(&exe, fs::Permissions::from_mode(0o755)).unwrap();
        }
        #[cfg(not(unix))]
        {
            fs::write(&exe, "@echo off\r\nexit /b 0\r\n").unwrap();
        }
        make_fake_ra_def(dir, &exe, template);
        let rom = dir.join("chrono.sfc");
        fs::write(&rom, b"ROM").unwrap();

        let app = AppState::new(
            Some(dir.join("data")),
            dir.to_path_buf(),
            Some("tok-resume".to_owned()),
        );
        let mut st = openbox_core::default_state();
        st["games"] = json!([
            {
                "game_id": "g-http-1",
                "name": "Chrono",
                "platform": "SNES",
                "path": rom.to_string_lossy(),
                "emulator_adapter_id": "test-ra",
            }
        ]);
        app.store.save(&st).unwrap();
        let gid = app.load_state().unwrap()["games"][0]["game_id"]
            .as_str()
            .unwrap()
            .to_owned();
        let router = build_router(HttpState::new(Arc::clone(&app), None));
        (router, app, spawn_marker, gid)
    }

    fn plant_generation(
        app: &AppState,
        gid: &str,
        capture_id: &str,
        bytes: &[u8],
        version: Option<&str>,
    ) {
        let state = app.load_state().unwrap();
        let game = &state["games"][0];
        let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
        let adapter = adapters.iter().find(|a| a.adapter_id == "test-ra").unwrap();
        let sdir = state_dir_for(game, &app.data_dir).unwrap();
        let gen_dir = sdir.join(GENERATIONS_DIRNAME);
        fs::create_dir_all(&gen_dir).unwrap();
        let rel = format!("{GENERATIONS_DIRNAME}/{capture_id}.state");
        fs::write(sdir.join(&rel), bytes).unwrap();
        let sha = hex::encode(Sha256::digest(bytes));
        let meta = json!({
            "schema_version": 2,
            "game_id": gid,
            "adapter_id": "test-ra",
            "emulator_version": version.unwrap_or(&emulator_fingerprint(Some(adapter))),
            "kind": "retroarch",
            "slot": "",
            "capture_id": capture_id,
            "file": rel,
            "sha256": sha,
            "size": bytes.len(),
            "captured_at": "2026-12-25T12:00:00",
            "launch_id": "run-1",
        });
        fs::write(
            sdir.join(STATE_META),
            serde_json::to_string_pretty(&meta).unwrap(),
        )
        .unwrap();
    }

    async fn req_json(
        router: &axum::Router,
        method: Method,
        uri: &str,
        body: Option<Value>,
        token: Option<&str>,
    ) -> (StatusCode, Value) {
        let mut builder = Request::builder()
            .method(method)
            .uri(uri)
            .header("Host", "127.0.0.1:8080")
            .header("Content-Type", "application/json");
        if let Some(t) = token {
            builder = builder.header("X-OpenBox-Token", t);
        }
        let b = match body {
            Some(v) => Body::from(serde_json::to_vec(&v).unwrap()),
            None => Body::empty(),
        };
        let resp = router
            .clone()
            .oneshot(builder.body(b).unwrap())
            .await
            .unwrap();
        let status = resp.status();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        (status, val)
    }

    #[tokio::test]
    async fn resume_http_expected_capture_id_409_and_validation_matrix() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app, spawn_marker, gid) =
            setup_http(dir.path(), "--appendconfig {state_config}");

        // Auth required
        let (st, _) = req_json(
            &router,
            Method::GET,
            &format!("/api/v2/resume/status?game_id={gid}"),
            None,
            None,
        )
        .await;
        assert_eq!(st, StatusCode::FORBIDDEN);

        // Missing state -> 404
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::NOT_FOUND);
        assert_eq!(body["code"], json!("RESUME_STATE_MISSING"));

        // Plant valid generation
        plant_generation(&app, &gid, "capture-aaa111", b"STATE-BYTES", None);
        let (st, status_body) = req_json(
            &router,
            Method::GET,
            &format!("/api/v2/resume/status?game_id={gid}"),
            None,
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(status_body["available"], json!(true));
        assert_eq!(status_body["state"]["capture_id"], json!("capture-aaa111"));

        // Mismatched expected_capture_id -> 409 RESUME_CAPTURE_CHANGED, NEVER spawns!
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-stale-999"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("RESUME_CAPTURE_CHANGED"));
        assert!(!spawn_marker.exists(), "must not spawn on 409 conflict");

        // Swapped/corrupted bytes -> 409 RESUME_STATE_CORRUPT, NEVER spawns!
        let sdir = state_dir_for(&app.load_state().unwrap()["games"][0], &app.data_dir).unwrap();
        fs::write(
            sdir.join(GENERATIONS_DIRNAME).join("capture-aaa111.state"),
            b"SWAPPED-BAD",
        )
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-aaa111"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("RESUME_STATE_CORRUPT"));
        assert!(!spawn_marker.exists());

        // Restore valid generation and test Hardcore -> 409 RESUME_HARDCORE_RESTRICTED
        plant_generation(&app, &gid, "capture-bbb222", b"GOOD-STATE", None);
        app.transact_state(|s| {
            s["settings"]["ra_hardcore"] = json!(true);
            Ok(())
        })
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-bbb222"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("RESUME_HARDCORE_RESTRICTED"));
        assert!(!spawn_marker.exists());

        // Turn Hardcore back off and test matching expected_capture_id -> 200 OK!
        app.transact_state(|s| {
            s["settings"]["ra_hardcore"] = json!(false);
            Ok(())
        })
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-bbb222"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "body={body}");
        assert_eq!(body["resumed_from_state"], json!(true));
        assert_eq!(body["capture_id"], json!("capture-bbb222"));

        // Wait briefly for the tiny fake_emu child to exit so registry clears.
        for _ in 0..100 {
            if app.registry.is_empty() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }

        // Legacy client WITHOUT expected_capture_id still works (200 OK).
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::OK, "body={body}");
        for _ in 0..100 {
            if app.registry.is_empty() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }

        // Discard preserves moments/ while clearing rolling state.
        let mdir = sdir.join(MOMENTS_DIRNAME);
        fs::create_dir_all(&mdir).unwrap();
        fs::write(mdir.join("m1.state"), b"MOMENT").unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume/discard",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(body["discarded"], json!(true));
        assert!(mdir.join("m1.state").is_file());
    }

    #[tokio::test]
    async fn resume_http_refuses_unsafe_legacy_dash_s_template() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app, spawn_marker, gid) =
            setup_http(dir.path(), "-s {state_path} --appendconfig {state_config}");
        plant_generation(&app, &gid, "capture-old", b"STATE", None);

        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("RESUME_UNSAFE_TEMPLATE"));
        assert!(!spawn_marker.exists());
    }

    #[tokio::test]
    async fn resume_http_disabled_custom_missing_path_stale_slot_running_and_host_route() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app, spawn_marker, gid) =
            setup_http(dir.path(), "--appendconfig {state_config}");
        plant_generation(&app, &gid, "capture-1", b"STATE-1", Some("ancient-ver"));

        // Invalid expected_capture_id type -> 400
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": 123})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("RESUME_CAPTURE_ID_INVALID"));

        // Stale state -> 409 RESUME_STATE_STALE
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-1"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("RESUME_STATE_STALE"));
        assert!(!spawn_marker.exists());

        // Host route /api/host/resume enforces expected_capture_id 409 too
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/host/resume",
            Some(json!({"game_id": gid, "expected_capture_id": "capture-wrong"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("RESUME_CAPTURE_CHANGED"));

        // Slot validation & persistence
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume/slot",
            Some(json!({"game_id": gid, "slot": "bad slot!"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("RESUME_SLOT_INVALID"));

        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume/slot",
            Some(json!({"game_id": gid, "slot": "slot_2"})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(body["slot"], json!("slot_2"));

        // Disabled setting -> 400 QUICK_RESUME_DISABLED
        app.transact_state(|s| {
            s["settings"]["quick_resume_enabled"] = json!(false);
            Ok(())
        })
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("QUICK_RESUME_DISABLED"));

        // Re-enable and test active session conflict -> 409 LAUNCH_ALREADY_ACTIVE
        app.transact_state(|s| {
            s["settings"]["quick_resume_enabled"] = json!(true);
            Ok(())
        })
        .unwrap();
        app.registry.lock().running.insert(
            "run-busy".to_owned(),
            json!({"stable_game_id": gid, "game": "Chrono"}),
        );
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(body["code"], json!("LAUNCH_ALREADY_ACTIVE"));
        app.registry.lock().running.remove("run-busy");

        // Custom launch command -> 400 RESUME_UNSUPPORTED
        app.transact_state(|s| {
            s["games"][0]["launch"] = json!("/bin/true {path}");
            Ok(())
        })
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("RESUME_UNSUPPORTED"));

        // Missing drive / ROM path -> 400 RESUME_PATH_MISSING
        app.transact_state(|s| {
            s["games"][0].as_object_mut().unwrap().remove("launch");
            s["games"][0]["path"] = json!("/nonexistent/drive/chrono.sfc");
            Ok(())
        })
        .unwrap();
        let (st, body) = req_json(
            &router,
            Method::POST,
            "/api/v2/resume",
            Some(json!({"game_id": gid})),
            Some("tok-resume"),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(body["code"], json!("RESUME_PATH_MISSING"));
    }
}
