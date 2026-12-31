//! Optional Strangler-Fig reverse proxy (`OPENBOX_STRANGLER_PY=1`) for incremental
//! Phases 3–9 rollout. Forwards not-yet-migrated routes to a private `web_app.py`
//! child sharing `data_dir` while Rust owns security headers, Host/auth/rate-limit,
//! and migrated routes. Disabled (zero Python spawned) once all routes run natively.

use std::io::{BufRead, BufReader};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use axum::body::Body;
use axum::http::header::{HeaderName, HeaderValue};
use axum::http::{HeaderMap, Method, StatusCode};
use axum::response::Response;
use parking_lot::Mutex;

use crate::middleware::json_response;

/// Error bodies (`instance`) must never echo `?token=<secret>` back to the client.
fn sanitized_instance(path_and_query: &str) -> String {
    let (path, query) = match path_and_query.split_once('?') {
        Some((path, query)) => (path, query),
        None => (path_and_query, ""),
    };
    crate::router::sanitize_instance(path, query)
}

pub struct StranglerProxy {
    base_url: String,
    py_token: String,
    client: reqwest::Client,
    child: Mutex<Option<Child>>,
}

impl StranglerProxy {
    pub fn spawn_if_enabled(root_dir: &Path, data_dir: &Path) -> Result<Option<Self>, String> {
        if std::env::var("OPENBOX_STRANGLER_PY").as_deref() != Ok("1") {
            return Ok(None);
        }
        let web_app = root_dir.join("web_app.py");
        if !web_app.is_file() {
            return Err(format!(
                "Strangler proxy requested but {} missing",
                web_app.display()
            ));
        }
        let py = openbox_platform::python_command();
        let mut child = Command::new(py)
            .args(["-B", &web_app.to_string_lossy(), "--no-browser"])
            .env("OPENBOX_DATA_DIR", data_dir)
            .env(openbox_platform::EXTERNAL_OPEN_DISABLED_ENV, "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("Failed to spawn strangler Python backend: {e}"))?;

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Could not capture strangler stdout".to_owned())?;
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::Builder::new()
            .name("openbox-strangler-boot".to_owned())
            .spawn(move || {
                let mut reader = BufReader::new(stdout);
                let mut line = String::new();
                loop {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) | Err(_) => {
                            let _ = tx.send(None);
                            break;
                        }
                        Ok(_) => {
                            let trimmed = line.trim();
                            if trimmed.starts_with("http://127.0.0.1:") {
                                let _ = tx.send(Some(trimmed.trim_end_matches('/').to_owned()));
                                break;
                            }
                        }
                    }
                }
            })
            .map_err(|e| format!("Failed spawning strangler reader: {e}"))?;
        let base_url = match rx.recv_timeout(Duration::from_secs(20)) {
            Ok(Some(url)) => url,
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("Strangler Python backend exited before printing URL".to_owned());
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("Timed out waiting for strangler Python backend URL".to_owned());
            }
        };
        // Fail fast: every proxied request authenticates with this token, so silently
        // defaulting to "" turned a missing/empty `server.token` into confusing 403s.
        let token_path = data_dir.join("server.token");
        let py_token = match std::fs::read_to_string(&token_path) {
            Ok(raw) => raw.trim().to_owned(),
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!(
                    "Strangler backend token {} is unreadable: {err}",
                    token_path.display()
                ));
            }
        };
        if py_token.is_empty() {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!(
                "Strangler backend token {} is empty; refusing to proxy without authentication",
                token_path.display()
            ));
        }
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            // Transparent byte pipe: the client's `accept-encoding` is relayed as-is, so
            // decompressing here would desync `content-encoding`/`content-length`.
            .gzip(false)
            .timeout(Duration::from_secs(30))
            .build()
            .map_err(|e| e.to_string())?;
        Ok(Some(Self {
            base_url,
            py_token,
            client,
            child: Mutex::new(Some(child)),
        }))
    }

    pub async fn forward(
        &self,
        method: &Method,
        path_and_query: &str,
        req_headers: &HeaderMap,
        body: Vec<u8>,
        request_id: &str,
    ) -> Response {
        let url = format!("{}{}", self.base_url, path_and_query);
        let req_method =
            reqwest::Method::from_bytes(method.as_str().as_bytes()).unwrap_or(reqwest::Method::GET);
        let mut builder = self
            .client
            .request(req_method, &url)
            .header("X-OpenBox-Token", &self.py_token);

        for name in [
            "content-type",
            "content-encoding",
            "accept",
            "accept-encoding",
            "if-none-match",
            "if-modified-since",
            "range",
            "x-openbox-api-version",
        ] {
            if let Some(val) = req_headers.get(name).and_then(|v| v.to_str().ok()) {
                builder = builder.header(name, val);
            }
        }
        if !body.is_empty() {
            builder = builder.body(body);
        }
        match builder.send().await {
            Ok(upstream) => {
                let status = StatusCode::from_u16(upstream.status().as_u16())
                    .unwrap_or(StatusCode::BAD_GATEWAY);
                let headers = upstream.headers().clone();
                // Stream instead of buffering: large media/backup downloads must not be
                // materialized in memory (OOM) before reaching the client.
                let mut resp = Response::new(Body::from_stream(upstream.bytes_stream()));
                *resp.status_mut() = status;
                for (k, v) in &headers {
                    let lower = k.as_str().to_ascii_lowercase();
                    // Hop-by-hop headers and framing headers are not relayed: the body is
                    // streamed, so hyper chooses the framing for the relayed response.
                    if matches!(
                        lower.as_str(),
                        "transfer-encoding" | "connection" | "server" | "content-length"
                    ) {
                        continue;
                    }
                    if let (Ok(hn), Ok(hv)) = (
                        HeaderName::from_bytes(k.as_str().as_bytes()),
                        HeaderValue::from_bytes(v.as_bytes()),
                    ) {
                        resp.headers_mut().append(hn, hv);
                    }
                }
                resp
            }
            Err(err) => json_response(
                StatusCode::BAD_GATEWAY,
                &serde_json::json!({
                    "error": format!("Strangler backend unreachable: {err}"),
                    "code": "UPSTREAM_UNAVAILABLE",
                    "request_id": request_id,
                }),
                &sanitized_instance(path_and_query),
            ),
        }
    }

    pub fn shutdown(&self) {
        if let Some(mut child) = self.child.lock().take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for StranglerProxy {
    fn drop(&mut self) {
        self.shutdown();
    }
}
