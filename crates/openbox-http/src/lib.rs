//! Axum-based HTTP server, security middleware, declarative 418-route contract registry,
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
    async fn contracts_match_419_api_routes() {
        assert_eq!(PUBLIC_API_ROUTES.len(), 415);
        assert_eq!(HOST_API_ROUTES.len(), 4);
        let dump = dump_contracts_json();
        assert_eq!(dump["app_version"], json!("3.2.0"));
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
        assert_eq!(ver["version"], json!("3.2.0"));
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
            "[localhost]evil.com",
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

    async fn post_json(
        router: &axum::Router,
        tok: &str,
        uri: &str,
        body: &Value,
    ) -> (StatusCode, Value) {
        let bytes = serde_json::to_vec(body).unwrap();
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(uri)
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", tok)
                    .header("Content-Type", "application/json")
                    .body(Body::from(bytes))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = resp.status();
        (status, body_json(resp).await)
    }

    async fn get_json(router: &axum::Router, tok: &str, uri: &str) -> (StatusCode, Value) {
        let resp = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(uri)
                    .header("Host", "127.0.0.1:8080")
                    .header("X-OpenBox-Token", tok)
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = resp.status();
        (status, body_json(resp).await)
    }

    #[tokio::test]
    async fn compact_import_apply_over_64kib_and_stale_or_malformed_rejections() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = app.token.clone();

        // Build a LaunchBox XML with 250 games so the full preview plan JSON exceeds MAX_BODY (65,536 bytes).
        let mut xml = String::from("<LaunchBox>");
        for i in 0..250 {
            xml.push_str(&format!(
                "<Game><ID>lb-{i}</ID><Title>Large Library Game {i:04}</Title>\
                 <ApplicationPath>C:\\Games\\SNES\\Game_{i:04}.sfc</ApplicationPath>\
                 <Platform>SNES</Platform><CommandLine>evil-{i}</CommandLine></Game>"
            ));
        }
        xml.push_str("</LaunchBox>");
        let lb_path = dir.path().join("large_lb.xml");
        std::fs::write(&lb_path, &xml).unwrap();

        let opts = json!({"path_mappings": [{"source": "C:\\Games", "destination": "/roms"}]});
        let (st, preview) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/preview",
            &json!({"xml_path": lb_path.to_string_lossy(), "options": opts}),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(preview["added"], json!(250));

        // Prove the full plan exceeds the 65,536-byte HTTP body cap -> rejected cleanly (400 Request is too large)!
        let full_body = serde_json::to_vec(&json!({
            "xml_path": lb_path.to_string_lossy(),
            "plan": preview["plan"],
            "preview_token": preview["preview_token"],
            "options": opts,
        }))
        .unwrap();
        assert!(full_body.len() > crate::middleware::MAX_BODY);
        let (st_oversized, body_oversized) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/apply",
            &json!({
                "xml_path": lb_path.to_string_lossy(),
                "plan": preview["plan"],
                "preview_token": preview["preview_token"],
                "options": opts,
            }),
        )
        .await;
        assert_eq!(st_oversized, StatusCode::BAD_REQUEST);
        assert!(
            body_oversized["error"]
                .as_str()
                .unwrap_or("")
                .to_lowercase()
                .contains("too large")
        );

        // Malformed compact requests MUST return 400 and NEVER fall through to unreviewed apply!
        for bad in [
            json!({"xml_path": lb_path.to_string_lossy(), "preview_token": preview["preview_token"]}),
            json!({"xml_path": lb_path.to_string_lossy(), "source_digest": preview["source_digest"]}),
            json!({"xml_path": lb_path.to_string_lossy(), "preview_token": "", "source_digest": preview["source_digest"]}),
            json!({"xml_path": lb_path.to_string_lossy(), "plan": Value::Null}),
            json!({"xml_path": lb_path.to_string_lossy(), "plan": {}}),
            json!({"xml_path": lb_path.to_string_lossy(), "preview_token": preview["preview_token"], "source_digest": preview["source_digest"], "options": "bad"}),
        ] {
            let (bad_st, _) =
                post_json(&router, &tok, "/api/v2/import/launchbox/apply", &bad).await;
            assert_eq!(bad_st, StatusCode::BAD_REQUEST);
            assert_eq!(
                app.load_state().unwrap()["games"].as_array().unwrap().len(),
                0
            );
        }

        // Stale options -> 409 Conflict
        let (st_opts, body_opts) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/apply",
            &json!({
                "xml_path": lb_path.to_string_lossy(),
                "options": {"overwrite_fields": true},
                "preview_token": preview["preview_token"],
                "source_digest": preview["source_digest"],
                "state_revision": preview["state_revision"],
            }),
        )
        .await;
        assert_eq!(st_opts, StatusCode::CONFLICT);
        assert_eq!(body_opts["code"], json!("LAUNCHBOX_STALE_PLAN"));

        // Stale exclusions via API -> 409 Conflict
        let (ex_st, _) = post_json(
            &router,
            &tok,
            "/api/v2/import/exclusions",
            &json!({"source": "launchbox", "external_id": "lb-0"}),
        )
        .await;
        assert_eq!(ex_st, StatusCode::OK);
        let (st_excl, body_excl) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/apply",
            &json!({
                "xml_path": lb_path.to_string_lossy(),
                "options": opts,
                "preview_token": preview["preview_token"],
                "source_digest": preview["source_digest"],
                "state_revision": preview["state_revision"],
            }),
        )
        .await;
        assert_eq!(st_excl, StatusCode::CONFLICT);
        assert_eq!(body_excl["code"], json!("LAUNCHBOX_STALE_PLAN"));
        assert_eq!(
            app.load_state().unwrap()["games"].as_array().unwrap().len(),
            0
        );

        // Re-preview after exclusion change and apply via tiny compact body (< 1 KiB)!
        let (st2, preview2) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/preview",
            &json!({"xml_path": lb_path.to_string_lossy(), "options": opts}),
        )
        .await;
        assert_eq!(st2, StatusCode::OK);
        assert_eq!(preview2["added"], json!(249));
        assert_eq!(preview2["excluded"], json!(1));
        let compact_req = json!({
            "xml_path": lb_path.to_string_lossy(),
            "options": opts,
            "preview_token": preview2["preview_token"],
            "source_digest": preview2["source_digest"],
            "state_revision": preview2["state_revision"],
        });
        assert!(serde_json::to_vec(&compact_req).unwrap().len() < 1024);
        let (st_ok, res_ok) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/apply",
            &compact_req,
        )
        .await;
        assert_eq!(st_ok, StatusCode::OK);
        assert_eq!(res_ok["added"], json!(249));
        assert_eq!(res_ok["excluded"], json!(1));
        let final_games = app.load_state().unwrap()["games"]
            .as_array()
            .unwrap()
            .clone();
        assert_eq!(final_games.len(), 249);
        assert!(final_games.iter().all(|g| g.get("launch").is_none()));
        assert_eq!(final_games[0]["path"], json!("/roms/SNES/Game_0001.sfc"));

        // Replaying the same compact apply after library changed -> 409 Conflict!
        let (st_lib, body_lib) = post_json(
            &router,
            &tok,
            "/api/v2/import/launchbox/apply",
            &compact_req,
        )
        .await;
        assert_eq!(st_lib, StatusCode::CONFLICT);
        assert_eq!(body_lib["code"], json!("LAUNCHBOX_STALE_PLAN"));

        // ES-DE compact apply + stale file rejection (409 ESDE_STALE_PLAN)
        let mut exml = String::from("<gameList>");
        for i in 0..250 {
            exml.push_str(&format!(
                "<game><id>es-{i}</id><path>/roms/es_{i:04}.zip</path><name>ESDE Game {i:04}</name></game>"
            ));
        }
        exml.push_str("</gameList>");
        let esde_path = dir.path().join("large_gamelist.xml");
        std::fs::write(&esde_path, &exml).unwrap();
        let (est, eprev) = post_json(
            &router,
            &tok,
            "/api/v2/import/esde/preview",
            &json!({"xml_path": esde_path.to_string_lossy()}),
        )
        .await;
        assert_eq!(est, StatusCode::OK);
        assert_eq!(eprev["counts"]["added"], json!(250));
        let ecompact = json!({
            "xml_path": esde_path.to_string_lossy(),
            "options": {},
            "preview_token": eprev["preview_token"],
            "source_digest": eprev["source_digest"],
            "state_revision": eprev["state_revision"],
        });
        assert!(serde_json::to_vec(&ecompact).unwrap().len() < 1024);

        // Modify ES-DE file on disk -> 409 ESDE_STALE_PLAN
        std::fs::write(&esde_path, format!("{exml} ")).unwrap();
        let (est_stale, ebody_stale) =
            post_json(&router, &tok, "/api/v2/import/esde/apply", &ecompact).await;
        assert_eq!(est_stale, StatusCode::CONFLICT);
        assert_eq!(ebody_stale["code"], json!("ESDE_STALE_PLAN"));

        // Restore file and apply via compact payload -> 200 OK
        std::fs::write(&esde_path, &exml).unwrap();
        let (est_ok, eres_ok) =
            post_json(&router, &tok, "/api/v2/import/esde/apply", &ecompact).await;
        assert_eq!(est_ok, StatusCode::OK);
        assert_eq!(eres_ok["added"], json!(250));
    }

    #[tokio::test]
    async fn metadata_match_scope_library_2048_small_body_and_201_bulk_accept_http() {
        use std::io::Write;

        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = app.token.clone();

        // Build a local metadata DB with exact entries and 1 ambiguous pair.
        let meta_dir = app.data_dir.join("metadata");
        std::fs::create_dir_all(&meta_dir).unwrap();
        let zip_path = dir.path().join("lb.zip");
        {
            let f = std::fs::File::create(&zip_path).unwrap();
            let mut zw = zip::ZipWriter::new(f);
            zw.start_file("Metadata.xml", zip::write::SimpleFileOptions::default())
                .unwrap();
            let mut db_xml = String::from("<LaunchBox>");
            for i in 0..20 {
                db_xml.push_str(&format!(
                    "<Game><DatabaseID>{}</DatabaseID><Name>Exact Title {i:04}</Name><Platform>Nintendo Entertainment System</Platform></Game>",
                    5000 + i
                ));
            }
            db_xml.push_str(
                "<Game><DatabaseID>9001</DatabaseID><Name>Ambig Title</Name><Platform>Nintendo Entertainment System</Platform></Game>\
                 <Game><DatabaseID>9002</DatabaseID><Name>Ambig Title (USA)</Name><Platform>Nintendo Entertainment System</Platform></Game>\
                 </LaunchBox>",
            );
            zw.write_all(db_xml.as_bytes()).unwrap();
            zw.finish().unwrap();
        }
        openbox_metadata::lbdb::build_database(&zip_path, &meta_dir.join("launchbox.db")).unwrap();

        // Populate 2,048 games with generated 32-char IDs (where {"game_ids":[...]} would exceed 65,536 bytes!).
        let mut games = Vec::with_capacity(2048);
        for i in 0..2048 {
            let gid = format!("gen-{i:028}");
            let name = if i < 20 {
                format!("Exact Title {i:04}")
            } else if i == 20 {
                "Ambig Title".to_owned()
            } else {
                format!("Unmatched Game {i:04}")
            };
            games.push(json!({"game_id": gid, "name": name, "platform": "NES"}));
        }
        let mut state = openbox_core::default_state();
        state["games"] = Value::Array(games);
        app.store.save(&state).unwrap();

        // Validation: missing scope + empty selection -> 400; mutually exclusive scope -> 400
        for bad in [
            json!({}),
            json!({"game_ids": []}),
            json!({"scope": "invalid"}),
            json!({"scope": "library", "game_ids": ["g1"]}),
            json!({"scope": "library", "game_ids": []}),
            json!({"scope": "library", "import_batch_id": "b1"}),
        ] {
            let (st, _) = post_json(&router, &tok, "/api/v2/metadata/matches/preview", &bad).await;
            assert_eq!(st, StatusCode::BAD_REQUEST);
        }

        // Valid scope="library" request body is tiny (19 bytes < 65,536 bytes)!
        let req_body = json!({"scope": "library"});
        assert!(serde_json::to_vec(&req_body).unwrap().len() < 64);
        let (st, queued) =
            post_json(&router, &tok, "/api/v2/metadata/matches/preview", &req_body).await;
        assert_eq!(st, StatusCode::ACCEPTED);
        assert_eq!(queued["scope"], json!("library"));
        assert_eq!(queued["target_count"], json!(2048));
        let pid = queued["preview_id"].as_str().unwrap().to_owned();

        // Poll until the background job finishes
        let mut doc = Value::Null;
        for _ in 0..100 {
            let (gst, gbody) = get_json(
                &router,
                &tok,
                &format!("/api/v2/metadata/matches/preview?preview_id={pid}"),
            )
            .await;
            assert_eq!(gst, StatusCode::OK);
            doc = gbody;
            if doc["state"] == json!("ready") {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(25)).await;
        }
        assert_eq!(doc["state"], json!("ready"));
        assert_eq!(doc["job_id"], queued["job_id"]);
        assert_eq!(doc["counts"]["auto_applied"], json!(20));
        assert_eq!(doc["counts"]["exact_review"], json!(1));
        assert_eq!(doc["counts"]["total"], json!(2048));
        assert_eq!(doc["counts"]["pending"], json!(0));

        // Verify actual committed library records match committed count!
        let saved = app.load_state().unwrap();
        let saved_games = saved["games"].as_array().unwrap();
        let linked = saved_games
            .iter()
            .filter(|g| g.get("launchbox_db_id").and_then(Value::as_str).is_some())
            .count();
        assert_eq!(linked, 20);
        // Ambiguous game was NOT auto-applied!
        assert!(saved_games[20].get("launchbox_db_id").is_none());

        // Fast 1-game preview submissions never race job_id persistence against worker completion
        let first_gid = saved_games[0]["game_id"].as_str().unwrap().to_owned();
        for _ in 0..5 {
            let (fst, fq) = post_json(
                &router,
                &tok,
                "/api/v2/metadata/matches/preview",
                &json!({"game_ids": [&first_gid]}),
            )
            .await;
            assert_eq!(fst, StatusCode::ACCEPTED);
            let fpid = fq["preview_id"].as_str().unwrap();
            let mut fdoc = Value::Null;
            for _ in 0..100 {
                let (gst, gbody) = get_json(
                    &router,
                    &tok,
                    &format!("/api/v2/metadata/matches/preview?preview_id={fpid}"),
                )
                .await;
                assert_eq!(gst, StatusCode::OK);
                fdoc = gbody;
                if fdoc["state"] == json!("ready") {
                    break;
                }
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
            assert_eq!(fdoc["state"], json!("ready"));
            assert_eq!(fdoc["job_id"], fq["job_id"]);
            assert_eq!(fdoc["counts"]["already_matched"], json!(1));
        }

        // HTTP 201-item review leaving exactly 1 undecided after accepting 200
        let mut items_map = serde_json::Map::new();
        for i in 1..=201 {
            let gid = format!("r-{i:03}");
            items_map.insert(
                gid.clone(),
                json!({
                    "game_id": gid,
                    "class": "likely",
                    "score": {"title_similarity": 0.95, "token_overlap": 0.9, "platform_exact": true, "reasons": []},
                    "current": {"title": format!("G {i}"), "platform": "NES"},
                    "proposed": {"database_id": format!("{}", 7000 + i), "title": format!("G {i}"), "platform": "NES"},
                    "alternatives": [],
                }),
            );
        }
        let p201 = json!({
            "preview_id": "http201",
            "revision": 1,
            "expires_at": "2099-01-01T00:00:00Z",
            "state": "ready",
            "cancelled": false,
            "job_id": Value::Null,
            "scope": "library",
            "target_count": 201,
            "game_ids": [],
            "import_batch_id": "",
            "counts": {"auto_applied": 0, "exact_review": 0, "likely": 201, "possible": 0, "unmatched": 0},
            "items": Value::Object(items_map),
            "decisions": {},
            "auto_applied": [],
        });
        openbox_metadata::lbdb::save_match_preview(&app.data_dir, &p201).unwrap();

        let (ist1, ipage1) = get_json(
            &router,
            &tok,
            "/api/v2/metadata/matches/items?preview_id=http201&class=likely&limit=200&undecided=1",
        )
        .await;
        assert_eq!(ist1, StatusCode::OK);
        assert_eq!(ipage1["items"].as_array().unwrap().len(), 200);
        let d_batch: Vec<Value> = ipage1["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|it| json!({"game_id": it["game_id"], "action": "accept", "database_id": null}))
            .collect();
        let (dst1, dres1) = post_json(
            &router,
            &tok,
            "/api/v2/metadata/matches/decisions",
            &json!({"preview_id": "http201", "revision": 1, "items": d_batch}),
        )
        .await;
        assert_eq!(dst1, StatusCode::OK);
        assert_eq!(dres1["accepted"], json!(200));
        assert_eq!(dres1["revision"], json!(2));
        assert_eq!(dres1["undecided_counts"]["likely"], json!(1));

        let (ist2, ipage2) = get_json(
            &router,
            &tok,
            "/api/v2/metadata/matches/items?preview_id=http201&class=likely&limit=200&undecided=1",
        )
        .await;
        assert_eq!(ist2, StatusCode::OK);
        assert_eq!(ipage2["items"].as_array().unwrap().len(), 1);
        assert_eq!(ipage2["total"], json!(1));
        assert!(ipage2["next_cursor"].is_null());
    }

    #[tokio::test]
    async fn progress_set_invalidates_discovery_cache_and_omits_empty_discovery_names() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = test_router(dir.path());
        let tok = "test-token-123";

        let mut st = openbox_core::default_state();
        st["games"] = json!([
            {
                "game_id": "g-prog-0",
                "name": "Chrono Trigger",
                "platform": "SNES",
                "path": "/roms/ct.sfc",
                "progress": "Playing",
                "rating": 5,
                "favorite": false
            },
            {
                "game_id": "g-prog-1",
                "name": "EarthBound",
                "platform": "SNES",
                "path": "/roms/eb.sfc",
                "progress": "Backlog",
                "rating": 4,
                "favorite": false
            },
            {
                "game_id": "g-prog-2",
                "name": "Hollow Knight",
                "platform": "PC",
                "path": "/games/hk",
                "progress": "Playing",
                "rating": 5,
                "favorite": false
            },
            {
                "game_id": "g-prog-3",
                "name": "Celeste",
                "platform": "PC",
                "path": "/games/celeste",
                "progress": "Backlog",
                "rating": 4,
                "favorite": false
            }
        ]);
        app.store.save(&st).unwrap();
        app.invalidate_caches();

        // Initial GET /api/v2/library warms DISCOVERY_CACHE; discovery_names must be omitted when empty.
        let (st1, lib1) = get_json(&router, tok, "/api/v2/library").await;
        assert_eq!(st1, StatusCode::OK);
        let cp1: Vec<u64> = lib1["discovery"]["continue_playing"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_u64)
            .collect();
        assert_eq!(cp1, vec![0, 2]);
        assert!(
            lib1["discovery"].get("discovery_names").is_none(),
            "empty discovery_names must be omitted to match Python parity"
        );

        // Mutate games[2] progress from Playing -> Beaten (index 2 is not in [0, len/2, len-1] for 4 games? idx 2 IS len/2, still same game_id/rating/favorite!).
        let (pst, pbody) = post_json(
            &router,
            tok,
            "/api/v2/library/progress/set",
            &json!({"game_id": "g-prog-2", "progress": "Beaten"}),
        )
        .await;
        assert_eq!(pst, StatusCode::OK, "progress/set failed: {pbody}");

        // Immediate GET /api/v2/library must reflect updated continue_playing without waiting 30s TTL.
        let (st2, lib2) = get_json(&router, tok, "/api/v2/library").await;
        assert_eq!(st2, StatusCode::OK);
        let cp2: Vec<u64> = lib2["discovery"]["continue_playing"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_u64)
            .collect();
        assert_eq!(
            cp2,
            vec![0],
            "DISCOVERY_CACHE must be invalidated immediately on progress/set"
        );
        assert!(lib2["discovery"].get("discovery_names").is_none());

        // Direct GET /api/v2/discovery must also omit empty discovery_names and stay fresh.
        let (dst, dbody) = get_json(&router, tok, "/api/v2/discovery").await;
        assert_eq!(dst, StatusCode::OK);
        let dcp: Vec<u64> = dbody["continue_playing"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_u64)
            .collect();
        assert_eq!(dcp, vec![0]);
        assert!(dbody.get("discovery_names").is_none());
    }
}
