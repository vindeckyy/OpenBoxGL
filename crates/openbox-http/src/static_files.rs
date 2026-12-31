//! Static file serving with ETag, Last-Modified, 304 Not Modified, and HTTP Range (206/416).
//! Mirrors `Handler.send_file`, `_api_get_index`, `_api_get_static`, `_api_get_locale`, `_api_get_favicon`.

use std::fs::File;
use std::io::SeekFrom;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use axum::body::Body;
use axum::http::header::{
    ACCEPT_RANGES, CONTENT_LENGTH, CONTENT_RANGE, ETAG, IF_MODIFIED_SINCE, IF_NONE_MATCH,
    LAST_MODIFIED, RANGE,
};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::Response;
use bytes::Bytes;
use futures_util::stream::try_unfold;
use openbox_core::ApiError;
use tokio::io::{AsyncReadExt, AsyncSeekExt};

use crate::middleware::{api_error_response, apply_security_headers, bytes_response};

const STREAM_CHUNK_BYTES: usize = 64 * 1024;

/// Does an `If-None-Match` header value revalidate `expected`?
///
/// Handles weak validators (`W/"..."`), comma-separated lists and `*`, which a plain
/// string comparison misses.
pub(crate) fn etag_matches(header_val: &str, expected: &str) -> bool {
    fn strip_weak(s: &str) -> &str {
        let t = s.trim();
        t.strip_prefix("W/")
            .or_else(|| t.strip_prefix("w/"))
            .unwrap_or(t)
    }
    let target = strip_weak(expected);
    header_val.split(',').any(|item| {
        let trimmed = item.trim();
        trimmed == "*" || strip_weak(trimmed) == target
    })
}

fn format_http_date(secs: i64) -> String {
    jiff::Timestamp::from_second(secs)
        .ok()
        .map(|ts| ts.strftime("%a, %d %b %Y %H:%M:%S GMT").to_string())
        .unwrap_or_else(|| "Thu, 01 Jan 1970 00:00:00 GMT".to_owned())
}

fn parse_http_date(raw: &str) -> Option<i64> {
    let trimmed = raw.trim();
    // IMF-fixdate: "Sun, 06 Nov 1994 08:49:37 GMT"
    jiff::civil::DateTime::strptime("%a, %d %b %Y %H:%M:%S GMT", trimmed)
        .ok()
        .and_then(|dt| jiff::tz::TimeZone::UTC.to_timestamp(dt).ok())
        .map(|ts| ts.as_second())
}

pub fn send_file(
    req_headers: &HeaderMap,
    path: &Path,
    content_type_override: Option<&str>,
    cache_control_override: Option<&str>,
    frameable: bool,
    request_id: &str,
    instance: &str,
) -> Response {
    let meta = match std::fs::metadata(path) {
        Ok(m) if m.is_file() => m,
        _ => {
            return api_error_response(
                &ApiError::route_not_found("Not found"),
                request_id,
                instance,
            );
        }
    };
    let size = meta.len();
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .unwrap_or_default();
    let mtime_ns = mtime.as_nanos();
    let mtime_secs = mtime.as_secs() as i64;
    let etag = format!("\"{mtime_ns:x}-{size:x}\"");
    let last_modified = format_http_date(mtime_secs);
    let content_type = content_type_override.map(str::to_owned).unwrap_or_else(|| {
        mime_guess::from_path(path)
            .first_or_octet_stream()
            .essence_str()
            .to_owned()
    });
    let cache_control = cache_control_override.unwrap_or("private, max-age=31536000, immutable");

    let inm = req_headers
        .get(IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if !inm.is_empty() && etag_matches(inm, &etag) {
        let mut resp = Response::new(Body::empty());
        *resp.status_mut() = StatusCode::NOT_MODIFIED;
        apply_security_headers(resp.headers_mut(), &content_type, cache_control, frameable);
        if let Ok(v) = HeaderValue::from_str(&etag) {
            resp.headers_mut().insert(ETAG, v);
        }
        if let Ok(v) = HeaderValue::from_str(&last_modified) {
            resp.headers_mut().insert(LAST_MODIFIED, v);
        }
        return resp;
    }
    if inm.is_empty()
        && let Some(ims) = req_headers
            .get(IF_MODIFIED_SINCE)
            .and_then(|v| v.to_str().ok())
        && let Some(since_secs) = parse_http_date(ims)
        && mtime_secs < since_secs + 1
    {
        let mut resp = Response::new(Body::empty());
        *resp.status_mut() = StatusCode::NOT_MODIFIED;
        apply_security_headers(resp.headers_mut(), &content_type, cache_control, frameable);
        if let Ok(v) = HeaderValue::from_str(&etag) {
            resp.headers_mut().insert(ETAG, v);
        }
        if let Ok(v) = HeaderValue::from_str(&last_modified) {
            resp.headers_mut().insert(LAST_MODIFIED, v);
        }
        return resp;
    }

    let mut start: u64 = 0;
    let mut end: u64 = size.saturating_sub(1);
    let mut status = StatusCode::OK;

    if let Some(range_raw) = req_headers
        .get(RANGE)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.strip_prefix("bytes="))
    {
        let spec = range_raw.split(',').next().unwrap_or("").trim();
        let Some((left, right)) = spec.split_once('-') else {
            return api_error_response(
                &ApiError::range_parse("Invalid byte range."),
                request_id,
                instance,
            );
        };
        if !left.is_empty() {
            let Ok(l) = left.parse::<u64>() else {
                return api_error_response(
                    &ApiError::range_parse("Invalid byte range."),
                    request_id,
                    instance,
                );
            };
            start = l;
            if !right.is_empty() {
                let Ok(r) = right.parse::<u64>() else {
                    return api_error_response(
                        &ApiError::range_parse("Invalid byte range."),
                        request_id,
                        instance,
                    );
                };
                end = r;
            }
        } else if !right.is_empty() {
            let Ok(suffix) = right.parse::<u64>() else {
                return api_error_response(
                    &ApiError::range_parse("Invalid byte range."),
                    request_id,
                    instance,
                );
            };
            start = size.saturating_sub(suffix);
        } else {
            return api_error_response(
                &ApiError::range_parse("Invalid byte range."),
                request_id,
                instance,
            );
        }
        if size == 0 || start >= size || end < start {
            let mut resp = Response::new(Body::empty());
            *resp.status_mut() = StatusCode::RANGE_NOT_SATISFIABLE;
            apply_security_headers(resp.headers_mut(), &content_type, cache_control, frameable);
            if let Ok(v) = HeaderValue::from_str(&format!("bytes */{size}")) {
                resp.headers_mut().insert(CONTENT_RANGE, v);
            }
            resp.headers_mut()
                .insert(CONTENT_LENGTH, HeaderValue::from_static("0"));
            return resp;
        }
        end = end.min(size - 1);
        status = StatusCode::PARTIAL_CONTENT;
    }

    let length = if size == 0 { 0 } else { end - start + 1 };
    let body = if length == 0 {
        Body::empty()
    } else {
        let Ok(file) = File::open(path) else {
            return api_error_response(
                &ApiError::route_not_found("Not found"),
                request_id,
                instance,
            );
        };
        // Stream lazily in 64 KiB chunks so large videos/ROMs/manuals never buffer in RAM.
        let state = (Some(file), None::<tokio::fs::File>, start, length);
        let stream = try_unfold(
            state,
            |(mut std_opt, mut async_opt, seek_pos, remaining)| async move {
                if remaining == 0 {
                    return Ok::<Option<(Bytes, _)>, std::io::Error>(None);
                }
                let mut f = match async_opt.take() {
                    Some(af) => af,
                    None => {
                        let std_file = std_opt
                            .take()
                            .ok_or_else(|| std::io::Error::other("missing file handle"))?;
                        let mut af = tokio::fs::File::from_std(std_file);
                        if seek_pos > 0 {
                            af.seek(SeekFrom::Start(seek_pos)).await?;
                        }
                        af
                    }
                };
                let to_read = (remaining as usize).min(STREAM_CHUNK_BYTES);
                let mut chunk = vec![0u8; to_read];
                let n = f.read(&mut chunk).await?;
                if n == 0 {
                    return Ok(None);
                }
                chunk.truncate(n);
                Ok(Some((
                    Bytes::from(chunk),
                    (None, Some(f), 0, remaining - (n as u64)),
                )))
            },
        );
        Body::from_stream(stream)
    };

    let mut resp = Response::new(body);
    *resp.status_mut() = status;
    apply_security_headers(resp.headers_mut(), &content_type, cache_control, frameable);
    resp.headers_mut()
        .insert(ACCEPT_RANGES, HeaderValue::from_static("bytes"));
    if let Ok(v) = HeaderValue::from_str(&etag) {
        resp.headers_mut().insert(ETAG, v);
    }
    if let Ok(v) = HeaderValue::from_str(&last_modified) {
        resp.headers_mut().insert(LAST_MODIFIED, v);
    }
    if let Ok(v) = HeaderValue::from_str(&length.to_string()) {
        resp.headers_mut().insert(CONTENT_LENGTH, v);
    }
    if status == StatusCode::PARTIAL_CONTENT
        && let Ok(v) = HeaderValue::from_str(&format!("bytes {start}-{end}/{size}"))
    {
        resp.headers_mut().insert(CONTENT_RANGE, v);
    }
    resp
}

/// Does `path` name something [`serve_public_route`] can answer?
///
/// Everything else is dispatched straight from the async worker, so only shell and asset
/// paths pay for the blocking-pool hop added by [`serve_public_route_blocking`] (RH-174).
pub fn is_public_route_path(path: &str) -> bool {
    matches!(
        path,
        "/" | "/index.html" | "/assets/placeholder-cover.svg" | "/favicon.ico" | "/favicon.svg"
    ) || path.starts_with("/locales/")
        || path.starts_with("/static/")
}

/// Run [`serve_public_route`] on Tokio's blocking pool.
///
/// `serve_public_route`/`send_file` are synchronous (`std::fs::read`, `metadata`,
/// `canonicalize`, `File::open`). Calling them directly from `dispatch_request` parks a
/// Tokio worker for the duration of the syscalls, which stalls every other request on
/// that worker when the filesystem is slow (NFS, cold cache, spinning disks). Handing the
/// whole path to `spawn_blocking` keeps the async workers free (RH-174).
pub async fn serve_public_route_blocking(
    root_dir: PathBuf,
    path: String,
    req_headers: HeaderMap,
    request_id: String,
    instance: String,
) -> Option<Response> {
    let fallback_id = request_id.clone();
    let fallback_instance = instance.clone();
    match tokio::task::spawn_blocking(move || {
        serve_public_route(&root_dir, &path, &req_headers, &request_id, &instance)
    })
    .await
    {
        Ok(resp) => resp,
        Err(err) => {
            tracing::warn!("static file task failed: {err}");
            Some(api_error_response(
                &ApiError::new(500, "INTERNAL_ERROR", "Internal request failure."),
                &fallback_id,
                &fallback_instance,
            ))
        }
    }
}

pub fn serve_public_route(
    root_dir: &Path,
    path: &str,
    req_headers: &HeaderMap,
    request_id: &str,
    instance: &str,
) -> Option<Response> {
    match path {
        "/" | "/index.html" => {
            let index = root_dir.join("index.html");
            match std::fs::read(&index) {
                Ok(bytes) => Some(bytes_response(
                    StatusCode::OK,
                    bytes,
                    "text/html; charset=utf-8",
                    "no-store",
                    false,
                    &[],
                )),
                Err(_) => Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                )),
            }
        }
        "/assets/placeholder-cover.svg" => Some(send_file(
            req_headers,
            &root_dir.join("assets").join("placeholder-cover.svg"),
            Some("image/svg+xml"),
            Some("public, max-age=31536000, immutable"),
            false,
            request_id,
            instance,
        )),
        "/favicon.ico" | "/favicon.svg" => {
            let icon = root_dir.join("openbox.svg");
            match std::fs::read(&icon) {
                Ok(bytes) => Some(bytes_response(
                    StatusCode::OK,
                    bytes,
                    "image/svg+xml",
                    "no-store",
                    false,
                    &[],
                )),
                Err(_) => Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                )),
            }
        }
        p if p.starts_with("/locales/") => {
            let name = p.strip_prefix("/locales/")?;
            if name.is_empty()
                || name.contains('/')
                || name.contains('\\')
                || name.contains('\0')
                || name == "."
                || name == ".."
                || !name.ends_with(".json")
            {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            }
            let base = root_dir.join("locales");
            let target = base.join(name);
            let (Ok(canon_base), Ok(canon_target)) =
                (std::fs::canonicalize(&base), std::fs::canonicalize(&target))
            else {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            };
            if !canon_target.starts_with(&canon_base) {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            }
            Some(send_file(
                req_headers,
                &canon_target,
                Some("application/json; charset=utf-8"),
                None,
                false,
                request_id,
                instance,
            ))
        }
        p if p.starts_with("/static/") => {
            let name = p.strip_prefix("/static/")?;
            if name.is_empty()
                || name.contains('/')
                || name.contains('\\')
                || name.contains('\0')
                || name == "."
                || name == ".."
            {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            }
            if name == "logo.png" {
                return Some(send_file(
                    req_headers,
                    &root_dir.join("assets").join("openbox-logo.png"),
                    Some("image/png"),
                    None,
                    false,
                    request_id,
                    instance,
                ));
            }
            let ct = if name.ends_with(".js") {
                "text/javascript; charset=utf-8"
            } else if name.ends_with(".svg") {
                "image/svg+xml"
            } else if name == "app.css" {
                "text/css; charset=utf-8"
            } else {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            };
            let base = root_dir.join("static");
            let target = base.join(name);
            let (Ok(canon_base), Ok(canon_target)) =
                (std::fs::canonicalize(&base), std::fs::canonicalize(&target))
            else {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            };
            if !canon_target.starts_with(&canon_base) {
                return Some(api_error_response(
                    &ApiError::route_not_found("Not found"),
                    request_id,
                    instance,
                ));
            }
            Some(send_file(
                req_headers,
                &canon_target,
                Some(ct),
                Some("no-cache"),
                false,
                request_id,
                instance,
            ))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// RH-174: only shell/asset paths pay for the blocking-pool hop; every API route
    /// keeps dispatching straight from the async worker.
    #[test]
    fn only_static_public_paths_use_the_blocking_pool() {
        for path in [
            "/",
            "/index.html",
            "/assets/placeholder-cover.svg",
            "/favicon.ico",
            "/favicon.svg",
            "/locales/en.json",
            "/static/app.css",
        ] {
            assert!(is_public_route_path(path), "{path} is a public asset path");
        }
        for path in ["/api/v2/version", "/api/backups", "/statical", "/index.htm"] {
            assert!(
                !is_public_route_path(path),
                "{path} must dispatch on the async worker"
            );
        }
    }

    /// RH-174: the public shell is served from the blocking pool and still answers.
    #[tokio::test]
    async fn the_public_shell_is_served_through_the_blocking_wrapper() {
        let dir = tempfile::tempdir().expect("temp dir");
        std::fs::write(dir.path().join("index.html"), b"<html>ok</html>").expect("index");
        let resp = serve_public_route_blocking(
            dir.path().to_path_buf(),
            "/".to_owned(),
            HeaderMap::new(),
            "req-1".to_owned(),
            "/".to_owned(),
        )
        .await
        .expect("the shell route answers");
        assert_eq!(resp.status(), StatusCode::OK);
    }
}
