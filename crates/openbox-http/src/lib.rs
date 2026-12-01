//! Axum-based HTTP server, security middleware, declarative 417-route contract registry,
//! static Range/304 file serving, SSE streaming, Strangler proxy, and domain handlers.

#![recursion_limit = "512"]

pub mod contracts;
pub mod handlers;
pub mod middleware;
pub mod router;
pub mod server;
pub mod sse;
pub mod static_files;
pub mod strangler;

pub use contracts::{
    CSP_DEFAULT, CSP_FRAMEABLE, HOST_API_ROUTES, PUBLIC_API_ROUTES, SHELL_ROUTES,
    dump_contracts_json, is_registered_api_route, public_twin_exists,
};
pub use router::{HttpState, build_router};
pub use server::{RunningServer, bind_loopback, serve};
pub use strangler::StranglerProxy;

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::{Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use openbox_runtime::{AppState, SSE_MAX_SUBSCRIBERS};
    use serde_json::{Value, json};
    use tower::ServiceExt;

    fn test_router(dir: &std::path::Path) -> (axum::Router, std::sync::Arc<AppState>) {
        std::fs::write(dir.join("index.html"), "<!doctype html><title>OB</title>").unwrap();
        std::fs::create_dir_all(dir.join("static")).unwrap();
        std::fs::write(dir.join("static").join("app.js"), "console.log('hi');").unwrap();
        std::fs::write(dir.join("openbox.svg"), "<svg/>").unwrap();
        let app = AppState::new(
            Some(dir.join("data")),
            dir.to_path_buf(),
            Some("test-token-123".to_owned()),
        );
        app.store.save(&openbox_core::default_state()).unwrap();
        let state = HttpState::new(std::sync::Arc::clone(&app), None);
        (build_router(state), app)
    }

    async fn body_json(resp: axum::response::Response) -> Value {
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[tokio::test]
    async fn contracts_match_417_api_routes() {
        assert_eq!(PUBLIC_API_ROUTES.len(), 413);
        assert_eq!(HOST_API_ROUTES.len(), 4);
        let dump = dump_contracts_json();
        assert_eq!(dump["app_version"], json!("3.1.0"));
        assert_eq!(dump["known_settings"].as_array().unwrap().len(), 161);
    }

    #[tokio::test]
    async fn security_host_auth_rate_limit_retired_and_csp() {
        let dir = tempfile::tempdir().unwrap();
        let (router, _app) = test_router(dir.path());

        // 1. Bad Host header -> 403 BAD_HOST + RFC 9457 problem+json
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header("Host", "evil.example.com:8080")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        assert!(
            resp.headers()["content-type"]
                .to_str()
                .unwrap()
                .starts_with("application/problem+json")
        );
        assert_eq!(resp.headers()["x-frame-options"], "DENY");
        assert_eq!(body_json(resp).await["code"], json!("BAD_HOST"));

        // 2. Public index.html works without token and carries CSP_DEFAULT
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header("Host", "127.0.0.1:8080")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.headers()["content-security-policy"], CSP_DEFAULT);

        // 3. Static asset ETag / 304 / Range 206 / 416
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.headers()["cache-control"], "no-cache");
        let etag = resp.headers()["etag"].to_str().unwrap().to_owned();

        let resp304 = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("If-None-Match", &etag)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp304.status(), StatusCode::NOT_MODIFIED);

        let resp206 = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("Range", "bytes=0-6")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp206.status(), StatusCode::PARTIAL_CONTENT);
        assert_eq!(resp206.headers()["content-range"], "bytes 0-6/18");

        let resp416 = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("Range", "bytes=999-1000")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp416.status(), StatusCode::RANGE_NOT_SATISFIABLE);

        // 4. Retired /api/v1/* -> 410 V1_API_REMOVED
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v1/library")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::GONE);
        assert_eq!(body_json(resp).await["code"], json!("V1_API_REMOVED"));

        // 5. Legacy host path -> 410 HOST_CHANNEL_RETIRED
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/native/capabilities")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::GONE);
        assert_eq!(body_json(resp).await["code"], json!("HOST_CHANNEL_RETIRED"));

        // 6. Unversioned /api/* with v2 twin -> 410 API_VERSION_REQUIRED
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/log")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::GONE);
        assert_eq!(body_json(resp).await["code"], json!("API_VERSION_REQUIRED"));

        // 7. Host API major version mismatch -> 409 HOST_API_UNSUPPORTED
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/host/capabilities")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .header("X-OpenBox-API-Version", "1.0")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::CONFLICT);
        assert_eq!(body_json(resp).await["code"], json!("HOST_API_UNSUPPORTED"));

        // 8. Native capabilities & version & jobs & health endpoints work
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/version")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let ver = body_json(resp).await;
        assert_eq!(ver["version"], json!("3.1.0"));
        assert_eq!(ver["state_schema"], json!(7));

        // 9. Auth rate-limiting: 9 wrong -> 403, 10th wrong -> 429 RATE_LIMITED
        for i in 1..=10 {
            let resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::GET)
                        .uri("/api/v2/jobs")
                        .header("Host", "127.0.0.1:8080")
                        .header("X-OpenBox-Token", "wrong")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            if i < 10 {
                assert_eq!(resp.status(), StatusCode::FORBIDDEN);
            } else {
                assert_eq!(resp.status(), StatusCode::TOO_MANY_REQUESTS);
                assert!(resp.headers().contains_key("retry-after"));
                assert_eq!(body_json(resp).await["code"], json!("RATE_LIMITED"));
            }
        }
    }

    #[tokio::test]
    async fn sse_returns_503_when_subscriber_cap_full() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let mut subs = Vec::new();
        for _ in 0..SSE_MAX_SUBSCRIBERS {
            subs.push(app.sse.subscribe().unwrap());
        }
        let resp = router
            .oneshot(
                Request::builder()
                    .uri("/api/v2/events")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", "test-token-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(resp.headers()["retry-after"], "5");
        assert_eq!(body_json(resp).await["code"], json!("SSE_BUSY"));
    }

    #[tokio::test]
    async fn host_header_static_traversal_and_problem_instance_redaction() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::create_dir_all(dir.path().join("locales")).unwrap();
        std::fs::write(dir.path().join("locales").join("en.json"), "{}").unwrap();
        let (router, _app) = test_router(dir.path());

        // Malformed Host headers must all get 403 BAD_HOST
        for bad_host in [
            "localhost:evil",
            "[::1]evil",
            "127.0.0.1:0",
            "localhost:",
            "[::1",
        ] {
            let resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .uri("/")
                        .header("Host", bad_host)
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "Host {bad_host} must be rejected"
            );
            assert_eq!(body_json(resp).await["code"], json!("BAD_HOST"));
        }

        // Valid IPv6 bracketed loopback must succeed
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header("Host", "[::1]:8080")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);

        // Static / locales backslash or dotdot traversal must fail (403/404), never 200
        for bad_path in [
            "/static/..\\index.html",
            "/locales/..\\library.json",
            "/static/..",
        ] {
            let resp = router
                .clone()
                .oneshot(
                    Request::builder()
                        .uri(bad_path)
                        .header("Host", "127.0.0.1:8080")
                        .body(Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert!(
                resp.status() == StatusCode::FORBIDDEN || resp.status() == StatusCode::NOT_FOUND,
                "path {bad_path} must be rejected, got {}",
                resp.status()
            );
        }

        // Query token must not leak in RFC 9457 `instance` on 403 error responses
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/jobs?token=supersecret&foo=bar")
                    .header("Host", "127.0.0.1:8080")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let body = body_json(resp).await;
        let inst = body["instance"].as_str().unwrap_or("");
        assert!(
            !inst.contains("supersecret"),
            "token leaked in RFC 9457 instance: {inst}"
        );
    }

    #[tokio::test]
    async fn send_file_range_malformed_weak_etag_and_streaming() {
        let dir = tempfile::tempdir().unwrap();
        let (router, _app) = test_router(dir.path());
        std::fs::write(
            dir.path().join("static").join("app.js"),
            b"0123456789abcdef",
        )
        .unwrap();

        // Malformed Range: bytes=- must fail with 400 RANGE_PARSE_ERROR
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("Range", "bytes=-")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
        assert_eq!(body_json(resp).await["code"], json!("RANGE_PARSE_ERROR"));

        // Valid Range: bytes=2-5 streams 206 Partial Content
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("Range", "bytes=2-5")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::PARTIAL_CONTENT);
        let etag = resp.headers()["etag"].to_str().unwrap().to_owned();
        let body = resp.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(&body[..], b"2345");

        // Weak ETag If-None-Match returns 304 Not Modified
        let resp304 = router
            .oneshot(
                Request::builder()
                    .uri("/static/app.js")
                    .header("Host", "127.0.0.1:8080")
                    .header("If-None-Match", format!("W/{etag}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp304.status(), StatusCode::NOT_MODIFIED);
    }

    #[test]
    fn zero_duplicate_handlers_across_all_417_routes() {
        let dir = tempfile::tempdir().unwrap();
        let (_router, app) = test_router(dir.path());
        let contracts = dump_contracts_json();
        let api = contracts.get("api_contracts").unwrap();
        let headers = axum::http::HeaderMap::new();
        let empty_payload = serde_json::Map::new();
        let mut duplicates = Vec::new();
        for key in ["public", "host"] {
            for entry in api[key].as_array().unwrap() {
                let method = entry["method"].as_str().unwrap();
                let path = entry["path"].as_str().unwrap();
                if matches!(
                    path,
                    "/api/v2/events"
                        | "/api/v2/netplay/lobby"
                        | "/api/v2/emulators/defs/update"
                        | "/api/v2/plugins/catalog"
                        | "/api/v2/deals/refresh"
                        | "/api/v2/deals/search"
                        | "/api/v2/update"
                        | "/api/v2/themes/open-folder"
                        | "/api/v2/desktop/install"
                ) {
                    continue;
                }
                let ctx = handlers::shared::RequestCtx {
                    app: std::sync::Arc::clone(&app),
                    path,
                    query: "",
                    instance: path,
                    request_id: "test-req",
                    headers: &headers,
                };
                let matches = if method == "POST" {
                    router::sync_handler_match_names(&ctx, Some(&empty_payload))
                } else {
                    router::sync_handler_match_names(&ctx, None)
                };
                if matches.len() > 1 {
                    duplicates.push(format!("{method} {path}: {matches:?}"));
                }
            }
        }
        assert!(
            duplicates.is_empty(),
            "shadowed routes found: {duplicates:?}"
        );
    }

    #[tokio::test]
    async fn m5_http_parity_contracts_405_theme_asset_highscores_audit_and_strict_400() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = app.token.clone();

        // 1. Non-GET/POST -> 405 METHOD_NOT_ALLOWED + Allow: GET, POST
        let put_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::PUT)
                    .uri("/api/v2/library")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(put_resp.status(), StatusCode::METHOD_NOT_ALLOWED);
        assert_eq!(put_resp.headers()["allow"], "GET, POST");
        assert_eq!(
            body_json(put_resp).await["code"],
            json!("METHOD_NOT_ALLOWED")
        );

        // 2. Missing theme-asset -> 404 HTTP_404
        let asset_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/theme-asset?name=none&path=click.ogg")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(asset_resp.status(), StatusCode::NOT_FOUND);
        assert_eq!(body_json(asset_resp).await["code"], json!("HTTP_404"));

        // 3. /api/v2/highscores without game_id -> 404 GAME_NOT_FOUND (no home leak)
        let hs_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/highscores")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(hs_resp.status(), StatusCode::NOT_FOUND);
        assert_eq!(body_json(hs_resp).await["code"], json!("GAME_NOT_FOUND"));

        // 4. /api/v2/launch/audit when unscanned -> {"scanned": false, "job": null}
        let audit_resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/api/v2/launch/audit")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(audit_resp.status(), StatusCode::OK);
        assert_eq!(
            body_json(audit_resp).await,
            json!({"scanned": false, "job": null})
        );

        // 5. POST /api/v2/favorite with {} -> 400 BAD_REQUEST; unknown game_id -> 400 BAD_REQUEST (matches Python uncaught IndexError)
        let fav_empty = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/v2/favorite")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .header("Content-Type", "application/json")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(fav_empty.status(), StatusCode::BAD_REQUEST);

        let fav_unknown = router
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/v2/favorite")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .header("Content-Type", "application/json")
                    .body(Body::from(r#"{"game_id":"missing-id"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(fav_unknown.status(), StatusCode::BAD_REQUEST);
        assert_eq!(body_json(fav_unknown).await["code"], json!("BAD_REQUEST"));
    }

    #[tokio::test]
    async fn projection_store_installed_and_playable_match_python_when_paths_missing() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = app.token.clone();

        let existing_file = dir.path().join("present.exe");
        std::fs::write(&existing_file, b"ok").unwrap();
        let existing_dir = dir.path().join("steam_app");
        std::fs::create_dir_all(&existing_dir).unwrap();
        let missing_file = dir.path().join("does_not_exist.exe");
        let missing_dir = dir.path().join("missing_steam_app");

        let mut state = openbox_core::default_state();
        state["games"] = json!([
            {
                "game_id": "steam-missing-path",
                "name": "Hollow Knight",
                "platform": "PC",
                "path": missing_file.to_string_lossy(),
                "steam_app_id": "367520"
            },
            {
                "game_id": "steam-missing-install-dir",
                "name": "Portal",
                "platform": "PC",
                "path": existing_file.to_string_lossy(),
                "install_dir": missing_dir.to_string_lossy(),
                "steam_app_id": "400"
            },
            {
                "game_id": "steam-present-install-dir",
                "name": "Half-Life",
                "platform": "PC",
                "path": existing_file.to_string_lossy(),
                "install_dir": existing_dir.to_string_lossy(),
                "steam_app_id": "70"
            },
            {
                "game_id": "store-explicit-false-with-launch",
                "name": "Uninstalled Store Game",
                "platform": "PC",
                "path": missing_file.to_string_lossy(),
                "launch": "steam://rungameid/10",
                "steam_app_id": "10",
                "store_catalog": true,
                "store_installed": false
            },
            {
                "game_id": "store-explicit-true",
                "name": "Installed Store Game",
                "platform": "PC",
                "path": missing_file.to_string_lossy(),
                "steam_app_id": "20",
                "store_installed": true
            },
            {
                "game_id": "local-missing-path",
                "name": "Quake",
                "platform": "PC",
                "path": missing_file.to_string_lossy()
            },
            {
                "game_id": "shelf-item",
                "name": "Board Game",
                "platform": "PC",
                "manual_entry": true,
                "store_installed": true
            }
        ]);
        app.store.save(&state).unwrap();
        app.cache.invalidate_all();

        let resp = router
            .oneshot(
                Request::builder()
                    .uri("/api/v2/library?offset=0&limit=10")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let payload = body_json(resp).await;
        let games = payload["games"].as_array().unwrap();
        assert_eq!(games.len(), 7);

        // 0: Steam game with missing path & omitted store_installed
        assert_eq!(games[0]["path_exists"], json!(false));
        assert_eq!(games[0]["store_installed"], json!(false));
        assert_eq!(games[0]["steam_installable"], json!(true));
        assert_eq!(games[0]["steam_repairable"], json!(false));
        assert_eq!(games[0]["playable"], json!(false));

        // 1: Steam game with existing path & missing install_dir
        assert_eq!(games[1]["path_exists"], json!(true));
        assert_eq!(games[1]["store_installed"], json!(false));
        assert_eq!(games[1]["steam_installable"], json!(true));
        assert_eq!(games[1]["steam_repairable"], json!(false));
        assert_eq!(games[1]["playable"], json!(false));

        // 2: Steam game with existing path & existing install_dir
        assert_eq!(games[2]["path_exists"], json!(true));
        assert_eq!(games[2]["store_installed"], json!(true));
        assert_eq!(games[2]["steam_installable"], json!(false));
        assert_eq!(games[2]["steam_repairable"], json!(true));
        assert_eq!(games[2]["playable"], json!(true));

        // 3: Explicit store_installed=false overrides launch string
        assert_eq!(games[3]["store_installed"], json!(false));
        assert_eq!(games[3]["playable"], json!(false));

        // 4: Explicit store_installed=true stays playable
        assert_eq!(games[4]["store_installed"], json!(true));
        assert_eq!(games[4]["playable"], json!(true));

        // 5: Local game with missing path
        assert_eq!(games[5]["path_exists"], json!(false));
        assert_eq!(games[5]["store_installed"], json!(false));
        assert_eq!(games[5]["playable"], json!(false));

        // 6: Shelf entry is never playable
        assert_eq!(games[6]["manual_entry"], json!(true));
        assert_eq!(games[6]["playable"], json!(false));
    }

    #[tokio::test]
    async fn library_integrity_endpoint_returns_category_objects_and_save_vault() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = app.token.clone();

        let missing = dir.path().join("missing_rom.sfc");
        let mut state = openbox_core::default_state();
        state["games"] = json!([
            {
                "game_id": "g-miss",
                "name": "Missing ROM",
                "platform": "SNES",
                "path": missing.to_string_lossy()
            }
        ]);
        app.store.save(&state).unwrap();

        let vault_dir = app.data_dir.join("save-vault");
        std::fs::create_dir_all(&vault_dir).unwrap();
        std::fs::write(
            vault_dir.join("index.json"),
            serde_json::to_vec(&json!({
                "snapshots": [
                    {"id": "snap-1", "bytes": 128, "game_key": "g-miss"}
                ]
            }))
            .unwrap(),
        )
        .unwrap();

        let resp = router
            .oneshot(
                Request::builder()
                    .uri("/api/v2/library/integrity")
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", &tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let report = body_json(resp).await;
        assert_eq!(report["status"], json!("warnings"));
        assert_eq!(report["exit_code"], json!(1));
        assert_eq!(
            report["categories"]["game_path_missing"]["severity"],
            json!("warning")
        );
        assert_eq!(report["categories"]["game_path_missing"]["count"], json!(1));
        assert_eq!(
            report["categories"]["game_path_missing"]["examples"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            report["save_vault"],
            json!({"snapshots": 1, "bytes": 128, "games": 1})
        );
    }
}
