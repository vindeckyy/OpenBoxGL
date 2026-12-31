//! Main HTTP request dispatcher applying OpenBox's exact security middleware chain,
//! native Rust handler modules, and optional Strangler-Fig reverse proxy fallback.

use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;

use axum::Router;
use axum::body::Body;
use axum::extract::{ConnectInfo, State};
use axum::http::{Method, Request, StatusCode};
use axum::response::Response;
use axum::routing::any;
use openbox_core::ApiError;
use openbox_runtime::AppState;
use serde_json::json;

use crate::contracts::is_registered_api_route;
use crate::handlers::{
    arcade, clips, collections, constellation, data, deals, defs, discovery, emulators, export,
    extensions, faugus, health, household, imports, insights, itinerary, jobs, launch, library,
    library_health, library_storage, media, metadata, moments, native, party, picker, pins,
    playerlog, resume, savevault, screenscraper, sessions, settings, setup, shared, steambridge,
    steamgrid, timemachine, trail, wine,
};
use crate::middleware::{
    AuthRateLimiter, MAX_BODY, REQUEST_TIMEOUT, api_error_response, check_host_api_version,
    check_retired_route, extract_token, is_loopback_host, is_public_get_path, is_static_asset_path,
    json_response, new_request_id,
};
use crate::sse::handle_sse;
use crate::static_files::{is_public_route_path, serve_public_route_blocking};
use crate::strangler::StranglerProxy;

pub struct HttpState {
    pub app: Arc<AppState>,
    pub auth: AuthRateLimiter,
    pub strangler: Option<Arc<StranglerProxy>>,
}

impl HttpState {
    pub fn new(app: Arc<AppState>, strangler: Option<Arc<StranglerProxy>>) -> Arc<Self> {
        app.register_cache_invalidate_hook(
            "discovery",
            Arc::new(openbox_discovery::discovery::clear_discovery_cache),
        );
        Arc::new(Self {
            app,
            auth: AuthRateLimiter::new(),
            strangler,
        })
    }
}

pub fn build_router(state: Arc<HttpState>) -> Router {
    Router::new()
        .route("/", any(dispatch_request))
        .route("/{*path}", any(dispatch_request))
        .with_state(state)
}

pub(crate) fn sanitize_instance(path: &str, _query: &str) -> String {
    // Strip the entire query string to match Python (`urlparse(self.path).path`),
    // ensuring `?token=` or any other query parameter never leaks into problem JSON.
    path.to_owned()
}

async fn dispatch_request(State(state): State<Arc<HttpState>>, req: Request<Body>) -> Response {
    let request_id = new_request_id();
    let method = req.method().clone();
    let uri = req.uri().clone();
    let path = uri.path().to_owned();
    let query = uri.query().unwrap_or("").to_owned();
    let instance = sanitize_instance(&path, &query);
    let headers = req.headers().clone();
    let client_ip = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip())
        .unwrap_or(IpAddr::V4(Ipv4Addr::LOCALHOST));

    tracing::debug!("HTTP {} {} started [{}]", method, path, request_id);

    // 1. Loopback Host header guard (closes DNS rebinding)
    if !is_loopback_host(&headers) {
        return json_response(
            StatusCode::FORBIDDEN,
            &json!({
                "error": "Request host is not allowed.",
                "code": "BAD_HOST",
                "request_id": request_id,
            }),
            &instance,
        );
    }

    // Only GET and POST are served by OpenBox
    if method != Method::GET && method != Method::POST {
        return api_error_response(
            &ApiError::new(405, "METHOD_NOT_ALLOWED", "Method not allowed.")
                .with_header("Allow", "GET, POST"),
            &request_id,
            &instance,
        );
    }

    // 2. Non-asset /static/* fails 404 before auth (matches routes.py:646)
    if method == Method::GET && path.starts_with("/static/") && !is_static_asset_path(&path) {
        return api_error_response(
            &ApiError::route_not_found("Not found"),
            &request_id,
            &instance,
        );
    }

    // 3. Token authentication + per-IP 10/60s sliding-window rate limiter
    let is_public = method == Method::GET && is_public_get_path(&path);
    if !is_public {
        let provided = extract_token(&headers, if query.is_empty() { None } else { Some(&query) });
        if let Some(resp) = state.auth.verify_token(
            &state.app.token,
            &provided,
            client_ip,
            &request_id,
            &instance,
        ) {
            return resp;
        }
    }

    // 4. Native host API major-version guard (/api/host/*)
    if let Err(err) = check_host_api_version(&headers, &path) {
        return api_error_response(&err, &request_id, &instance);
    }

    // 5. Retired route guards (/api/v1/*, legacy host paths, unversioned /api/*)
    if let Err(err) = check_retired_route(&method, &path) {
        return api_error_response(&err, &request_id, &instance);
    }

    fn timeout_or_join_error(kind: &str, request_id: &str, instance: &str) -> Response {
        json_response(
            if kind == "timeout" {
                StatusCode::GATEWAY_TIMEOUT
            } else {
                StatusCode::INTERNAL_SERVER_ERROR
            },
            &json!({
                "error": if kind == "timeout" {
                    "Request timed out."
                } else {
                    "Internal request failure."
                },
                "code": if kind == "timeout" {
                    "REQUEST_TIMEOUT"
                } else {
                    "INTERNAL_ERROR"
                },
                "request_id": request_id,
            }),
            instance,
        )
    }

    if method == Method::GET {
        // Public shell, static assets, locales, favicon. `serve_public_route` is
        // synchronous std::fs work, so it runs on the blocking pool instead of parking a
        // Tokio worker (RH-174).
        if is_public_route_path(&path)
            && let Some(resp) = serve_public_route_blocking(
                state.app.root_dir.clone(),
                path.clone(),
                headers.clone(),
                request_id.clone(),
                instance.clone(),
            )
            .await
        {
            return resp;
        }
        // SSE event stream
        if path == "/api/v2/events" {
            return handle_sse(Arc::clone(&state.app), &instance);
        }
        // Async external-network GET routes (never block Tokio worker)
        if path == "/api/v2/netplay/lobby" {
            return match tokio::time::timeout(REQUEST_TIMEOUT, openbox_emulators::netplay::lobby())
                .await
            {
                Ok(res) => json_response(StatusCode::OK, &res, &instance),
                Err(_) => timeout_or_join_error("timeout", &request_id, &instance),
            };
        }
        if path.starts_with("/api/v2/emulators/defs/") {
            let ctx = shared::RequestCtx {
                app: Arc::clone(&state.app),
                path: &path,
                query: &query,
                instance: &instance,
                request_id: &request_id,
                headers: &headers,
            };
            match tokio::time::timeout(REQUEST_TIMEOUT, defs::handle_get(&ctx)).await {
                Ok(Some(resp)) => return resp,
                Ok(None) => {}
                Err(_) => return timeout_or_join_error("timeout", &request_id, &instance),
            }
        }
        // Offload all synchronous domain GET handlers onto Tokio's blocking pool cleanly
        let owned = shared::OwnedRequestCtx {
            app: Arc::clone(&state.app),
            path: path.clone(),
            query: query.clone(),
            instance: instance.clone(),
            request_id: request_id.clone(),
            headers: headers.clone(),
        };
        let sync_res = tokio::time::timeout(
            REQUEST_TIMEOUT,
            tokio::task::spawn_blocking(move || dispatch_sync_get(&owned.as_ctx())),
        )
        .await;
        match sync_res {
            Ok(Ok(Some(resp))) => return resp,
            Ok(Ok(None)) => {}
            Ok(Err(_)) => return timeout_or_join_error("join", &request_id, &instance),
            Err(_) => return timeout_or_join_error("timeout", &request_id, &instance),
        }
        // Optional Strangler Proxy for unmigrated registered routes during Phases 3–9
        if is_registered_api_route("GET", &path)
            && let Some(proxy) = &state.strangler
        {
            return proxy
                .forward(&method, &instance, &headers, Vec::new(), &request_id)
                .await;
        }
        return api_error_response(
            &ApiError::route_not_found("Not found"),
            &request_id,
            &instance,
        );
    }

    // POST: enforce MAX_BODY and JSON object contract
    let body_bytes = match read_bounded_body(req.into_body(), MAX_BODY).await {
        Ok(bytes) => bytes,
        Err(msg) => {
            return api_error_response(&ApiError::bad_request(msg), &request_id, &instance);
        }
    };
    let payload = match shared::parse_json_object(&body_bytes) {
        Ok(obj) => obj,
        Err(err) => return api_error_response(&err, &request_id, &instance),
    };

    if path.starts_with("/api/v2/emulators/defs/") {
        let ctx = shared::RequestCtx {
            app: Arc::clone(&state.app),
            path: &path,
            query: &query,
            instance: &instance,
            request_id: &request_id,
            headers: &headers,
        };
        match tokio::time::timeout(REQUEST_TIMEOUT, defs::handle_post(&ctx, &payload)).await {
            Ok(Some(resp)) => return resp,
            Ok(None) => {}
            Err(_) => return timeout_or_join_error("timeout", &request_id, &instance),
        }
    }

    // Async external-network POST routes (never block Tokio worker)
    if path == "/api/v2/webhooks/test" {
        let ctx = shared::RequestCtx {
            app: Arc::clone(&state.app),
            path: &path,
            query: &query,
            instance: &instance,
            request_id: &request_id,
            headers: &headers,
        };
        match tokio::time::timeout(REQUEST_TIMEOUT, library::handle_post_async(&ctx, &payload))
            .await
        {
            Ok(Some(resp)) => return resp,
            Ok(None) => {}
            Err(_) => return timeout_or_join_error("timeout", &request_id, &instance),
        }
    }

    // Offload all synchronous domain POST handlers onto Tokio's blocking pool cleanly
    let owned = shared::OwnedRequestCtx {
        app: Arc::clone(&state.app),
        path: path.clone(),
        query: query.clone(),
        instance: instance.clone(),
        request_id: request_id.clone(),
        headers: headers.clone(),
    };
    let sync_res = tokio::time::timeout(
        REQUEST_TIMEOUT,
        tokio::task::spawn_blocking(move || dispatch_sync_post(&owned.as_ctx(), &payload)),
    )
    .await;
    match sync_res {
        Ok(Ok(Some(resp))) => return resp,
        Ok(Ok(None)) => {}
        Ok(Err(_)) => return timeout_or_join_error("join", &request_id, &instance),
        Err(_) => return timeout_or_join_error("timeout", &request_id, &instance),
    }

    // Optional Strangler Proxy for unmigrated registered POST routes during Phases 3–9
    if is_registered_api_route("POST", &path)
        && let Some(proxy) = &state.strangler
    {
        return proxy
            .forward(&method, &instance, &headers, body_bytes, &request_id)
            .await;
    }

    api_error_response(
        &ApiError::route_not_found("Not found"),
        &request_id,
        &instance,
    )
}

fn dispatch_sync_get(ctx: &shared::RequestCtx<'_>) -> Option<Response> {
    if let Some(resp) = native::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = jobs::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = health::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = launch::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = sessions::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = emulators::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = wine::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = faugus::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = arcade::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = library::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = library_storage::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = settings::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = imports::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = setup::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = metadata::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = media::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = screenscraper::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = steamgrid::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = trail::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = deals::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = data::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = savevault::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = timemachine::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = library_health::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = household::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = export::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = discovery::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = constellation::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = insights::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = party::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = collections::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = playerlog::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = itinerary::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = extensions::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = steambridge::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = clips::handle_get(ctx) {
        return Some(resp);
    }
    if let Some(resp) = resume::handle_get(ctx) {
        return Some(resp);
    }
    moments::handle_get(ctx)
}

fn dispatch_sync_post(
    ctx: &shared::RequestCtx<'_>,
    payload: &serde_json::Map<String, serde_json::Value>,
) -> Option<Response> {
    if let Some(resp) = native::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = jobs::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = health::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = launch::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = sessions::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = emulators::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = faugus::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = arcade::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = library::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = library_storage::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = settings::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = imports::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = setup::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = metadata::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = media::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = screenscraper::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = steamgrid::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = trail::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = deals::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = data::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = savevault::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = timemachine::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = library_health::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = household::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = export::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = discovery::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = picker::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = pins::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = insights::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = party::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = collections::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = playerlog::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = itinerary::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = extensions::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = steambridge::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = clips::handle_post(ctx, payload) {
        return Some(resp);
    }
    if let Some(resp) = resume::handle_post(ctx, payload) {
        return Some(resp);
    }
    moments::handle_post(ctx, payload)
}

#[cfg(test)]
pub(crate) fn sync_handler_match_names(
    ctx: &shared::RequestCtx<'_>,
    payload: Option<&serde_json::Map<String, serde_json::Value>>,
) -> Vec<&'static str> {
    let mut matched = Vec::new();
    if let Some(p) = payload {
        macro_rules! check_post {
            ($m:ident) => {
                if $m::handle_post(ctx, p).is_some() {
                    matched.push(stringify!($m));
                }
            };
        }
        check_post!(native);
        check_post!(jobs);
        check_post!(health);
        check_post!(launch);
        check_post!(sessions);
        check_post!(emulators);
        check_post!(faugus);
        check_post!(arcade);
        check_post!(library);
        check_post!(library_storage);
        check_post!(settings);
        check_post!(imports);
        check_post!(setup);
        check_post!(metadata);
        check_post!(media);
        check_post!(screenscraper);
        check_post!(steamgrid);
        check_post!(trail);
        check_post!(deals);
        check_post!(data);
        check_post!(savevault);
        check_post!(timemachine);
        check_post!(library_health);
        check_post!(household);
        check_post!(export);
        check_post!(discovery);
        check_post!(picker);
        check_post!(pins);
        check_post!(insights);
        check_post!(party);
        check_post!(collections);
        check_post!(playerlog);
        check_post!(itinerary);
        check_post!(extensions);
        check_post!(steambridge);
        check_post!(clips);
        check_post!(resume);
        check_post!(moments);
    } else {
        macro_rules! check_get {
            ($m:ident) => {
                if $m::handle_get(ctx).is_some() {
                    matched.push(stringify!($m));
                }
            };
        }
        check_get!(native);
        check_get!(jobs);
        check_get!(health);
        check_get!(launch);
        check_get!(sessions);
        check_get!(emulators);
        check_get!(wine);
        check_get!(faugus);
        check_get!(arcade);
        check_get!(library);
        check_get!(library_storage);
        check_get!(settings);
        check_get!(imports);
        check_get!(setup);
        check_get!(metadata);
        check_get!(media);
        check_get!(screenscraper);
        check_get!(steamgrid);
        check_get!(trail);
        check_get!(deals);
        check_get!(data);
        check_get!(savevault);
        check_get!(timemachine);
        check_get!(library_health);
        check_get!(household);
        check_get!(export);
        check_get!(discovery);
        check_get!(constellation);
        check_get!(insights);
        check_get!(party);
        check_get!(collections);
        check_get!(playerlog);
        check_get!(itinerary);
        check_get!(extensions);
        check_get!(steambridge);
        check_get!(clips);
        check_get!(resume);
        check_get!(moments);
    }
    matched
}

async fn read_bounded_body(body: Body, limit: usize) -> Result<Vec<u8>, &'static str> {
    let mut out = Vec::new();
    let mut stream = body.into_data_stream();
    use futures_util::StreamExt;
    while let Some(chunk) = stream.next().await {
        let bytes = chunk.map_err(|_| "Request body was truncated.")?;
        if out.len().saturating_add(bytes.len()) > limit {
            return Err("Request is too large.");
        }
        out.extend_from_slice(&bytes);
    }
    Ok(out)
}
