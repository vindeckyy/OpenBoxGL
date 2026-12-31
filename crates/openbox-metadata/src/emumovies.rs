//! EmuMovies media provider: credentials, a header-only search probe, and a
//! bounded streaming download (`pkg/parity/parity_emumovies.py` +
//! `parity_integrations.py`).

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use openbox_io::{atomic_write_text, emumovies_from_env};
use openbox_platform::contained_path;
use parking_lot::Mutex;
use regex::Regex;
use serde_json::{Value, json};

use crate::http::{HttpRequestOpts, download_file_sync, http_probe_raw, urlencode};

pub const EMUMOVIES_ENDPOINT: &str = "https://api.emumovies.com/v1/media";
const MAX_RETRIES: usize = 2;
const RETRY_DELAYS_SECS: &[u64] = &[2, 8];
/// Longest `Retry-After` a 429 may ask us to wait before the built-in backoff.
const MAX_RETRY_AFTER_SECS: f64 = 60.0;
const RATE_LIMIT: Duration = Duration::from_secs(1);
/// Bytes of a 4xx body kept for the diagnostic excerpt. The media endpoint
/// answers a search with the asset itself, so the probe never buffers more.
const MAX_ERROR_EXCERPT: usize = 300;

static REQUEST_LOCK: LazyLock<Mutex<Option<Instant>>> = LazyLock::new(|| Mutex::new(None));
static SLUG_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^a-z0-9_-]+").unwrap());
static SAFE_EXT_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\.[a-z0-9]{1,8}$").unwrap());
static HTTPS_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)^https://[^/\s]+/").unwrap());

pub fn endpoint_kind(kind: &str) -> Option<&'static str> {
    match kind {
        "cover" | "box_front" => Some("box"),
        "box_back" => Some("boxback"),
        "box_spine" => Some("boxspine"),
        "box_3d" => Some("box3d"),
        "screenshots" => Some("snap"),
        "title_screen" => Some("title"),
        "banner" => Some("marquee"),
        "cart_front" => Some("cart"),
        "cart_back" => Some("cartback"),
        "disc" => Some("disc"),
        "clear_logo" => Some("logo"),
        "video_snap" | "video_theme" => Some("video"),
        "manual" => Some("manual"),
        "music" => Some("music"),
        _ => None,
    }
}

pub fn compat_canonical_kind(media_type: &str) -> Option<&'static str> {
    match media_type.trim().to_lowercase().as_str() {
        "cover" | "box_front" | "box" | "boxfront" => Some("cover"),
        "box_back" | "boxback" => Some("box_back"),
        "box_spine" | "boxspine" => Some("box_spine"),
        "box_3d" | "box3d" => Some("box_3d"),
        "screenshots" | "snap" | "screenshot" => Some("screenshots"),
        "title_screen" | "titlescreen" | "title" => Some("title_screen"),
        "banner" | "marquee" => Some("banner"),
        "cart_front" | "cart" | "cartfront" => Some("cart_front"),
        "cart_back" | "cartback" => Some("cart_back"),
        "disc" => Some("disc"),
        "clear_logo" | "logo" | "clearlogo" => Some("clear_logo"),
        "video_snap" | "video" | "snapvideo" => Some("video_snap"),
        "video_theme" => Some("video_theme"),
        "manual" => Some("manual"),
        "music" => Some("music"),
        _ => None,
    }
}

pub fn emumovies_type_field(media_type: &str) -> Option<&'static str> {
    // The accepted media types are exactly `compat_canonical_kind`'s, so the
    // manual route can always resolve what it lets through, and the canonical
    // kind is the library field it fills (PP-09).
    compat_canonical_kind(media_type)
}

/// The credentials saved in `emumovies.json`, or `None`.
///
/// A file holding a username with no password is not a usable pair: EmuMovies
/// authenticates with HTTP Basic and needs both halves, so a half-written file
/// must fall through to the environment instead of reporting a configured
/// account that cannot authenticate.
fn stored_credentials(path: &Path) -> Option<(String, String)> {
    let raw = fs::read_to_string(path).ok()?;
    let val: Value = serde_json::from_str(&raw).ok()?;
    let user = val
        .get("username")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    let pass = val
        .get("password")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    if user.is_empty() || pass.is_empty() {
        return None;
    }
    Some((user, pass))
}

pub fn load_emumovies_credentials(data_dir: &Path) -> (String, String) {
    if let Some(pair) = stored_credentials(&data_dir.join("emumovies.json")) {
        return pair;
    }
    if let Some((u, p)) = emumovies_from_env() {
        return (u, p);
    }
    (String::new(), String::new())
}

pub fn save_emumovies_credentials(
    data_dir: &Path,
    username: &str,
    password: &str,
) -> Result<Value, String> {
    let path = data_dir.join("emumovies.json");
    let mut pass = password.trim().to_owned();
    if pass.is_empty() {
        // A blank password means "keep the saved one": Settings only sends the
        // password when the user retypes it, and writing "" used to silently
        // wipe a working EmuMovies account.
        pass = stored_credentials(&path)
            .map(|(_, p)| p)
            .unwrap_or_default();
    }
    let body = serde_json::to_string_pretty(&json!({
        "username": username.trim(),
        "password": pass,
    }))
    .map_err(|e| e.to_string())?;
    atomic_write_text(&path, &body, 0o600).map_err(|e| e.to_string())?;
    Ok(json!({"configured": true}))
}

fn throttle() {
    let mut guard = REQUEST_LOCK.lock();
    if let Some(last) = *guard {
        let elapsed = last.elapsed();
        if elapsed < RATE_LIMIT {
            std::thread::sleep(RATE_LIMIT - elapsed);
        }
    }
    *guard = Some(Instant::now());
}

fn basic_auth(username: &str, password: &str) -> Result<String, String> {
    let u = username.trim();
    let p = password.trim();
    if u.is_empty() || p.is_empty() {
        return Err("Configure EmuMovies credentials in Settings first.".to_owned());
    }
    Ok(format!("Basic {}", STANDARD.encode(format!("{u}:{p}"))))
}

pub fn extension_for(content_type: &str, url: &str, kind: &str) -> String {
    match content_type.trim().to_ascii_lowercase().as_str() {
        "image/jpeg" | "image/jpg" => return ".jpg".to_owned(),
        "image/png" => return ".png".to_owned(),
        "image/webp" => return ".webp".to_owned(),
        "image/gif" => return ".gif".to_owned(),
        "video/mp4" => return ".mp4".to_owned(),
        "video/webm" => return ".webm".to_owned(),
        "video/x-matroska" => return ".mkv".to_owned(),
        "audio/mpeg" | "audio/mp3" => return ".mp3".to_owned(),
        "audio/ogg" | "application/ogg" => return ".ogg".to_owned(),
        "application/pdf" => return ".pdf".to_owned(),
        _ => {}
    }
    let suffix = Path::new(url.split('?').next().unwrap_or(url))
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| format!(".{}", s.to_ascii_lowercase()))
        .unwrap_or_default();
    if SAFE_EXT_RE.is_match(&suffix) {
        return suffix;
    }
    match kind {
        "video_snap" | "video_theme" => ".mp4".to_owned(),
        "music" => ".mp3".to_owned(),
        "manual" => ".pdf".to_owned(),
        _ => ".jpg".to_owned(),
    }
}

/// Backoff before the next attempt, honoring a short numeric `Retry-After`.
fn retry_delay(retry_after: &str, attempt: usize) -> Duration {
    if let Ok(secs) = retry_after.trim().parse::<f64>()
        && secs > 0.0
    {
        return Duration::from_secs_f64(secs.min(MAX_RETRY_AFTER_SECS));
    }
    Duration::from_secs(RETRY_DELAYS_SECS[attempt.min(RETRY_DELAYS_SECS.len() - 1)])
}

fn slug(val: &str, fallback: &str) -> String {
    let lower = val.to_lowercase();
    let cleaned = SLUG_RE.replace_all(&lower, "-");
    let trimmed = cleaned.trim_matches(|c| c == '-' || c == '_');
    let chosen = if trimmed.is_empty() {
        fallback
    } else {
        trimmed
    };
    chosen.chars().take(80).collect()
}

/// Resolve one media kind to a download candidate.
///
/// The endpoint answers with the asset itself, so this only inspects the
/// status line and headers: the body is dropped unread on success and the
/// asset itself is streamed to disk by [`download`] under its media-size
/// limit. A 4xx other than 429 is permanent; 429, 5xx, and transport failures
/// are retried twice, honoring a short `Retry-After`.
pub fn search(game: &Value, kind: &str, username: &str, password: &str) -> Result<Value, String> {
    let Some(ep_kind) = endpoint_kind(kind) else {
        return Err(format!("Unsupported EmuMovies media kind: {kind}"));
    };
    let auth = basic_auth(username, password)?;
    let platform = game
        .get("platform")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("Arcade");
    let name = game
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let query = urlencode(&[("system", platform.to_owned()), ("search", name.to_owned())]);
    let url = format!("{EMUMOVIES_ENDPOINT}/{ep_kind}?{query}");
    let mut last_error = String::new();

    for attempt in 0..=MAX_RETRIES {
        throttle();
        match http_probe_raw(
            &url,
            &[
                ("Authorization", auth.clone()),
                ("User-Agent", "OpenBox/1".to_owned()),
            ],
            HttpRequestOpts::new(30, MAX_ERROR_EXCERPT),
        ) {
            Ok(resp) => {
                if resp.status == 429 || resp.status >= 500 {
                    // 429 means "come back later": treating it as a permanent
                    // client error failed every download while EmuMovies was
                    // rate limiting, unlike every other provider (PP-180).
                    last_error = format!("HTTP {}", resp.status);
                    if attempt < MAX_RETRIES {
                        std::thread::sleep(retry_delay(&resp.retry_after, attempt));
                        continue;
                    }
                    return Err(format!("EmuMovies request failed: {last_error}"));
                }
                if (400..500).contains(&resp.status) {
                    let excerpt = String::from_utf8_lossy(
                        &resp.body[..resp.body.len().min(MAX_ERROR_EXCERPT)],
                    )
                    .trim()
                    .to_owned();
                    return Err(format!(
                        "EmuMovies request failed (HTTP {}): {}",
                        resp.status,
                        if excerpt.is_empty() {
                            "permanent error"
                        } else {
                            &excerpt
                        }
                    ));
                }
                return Ok(json!({
                    "kind": kind,
                    "endpoint_kind": ep_kind,
                    "url": url,
                    "platform": platform,
                    "name": name,
                    "content_type": resp.content_type,
                    "headers": {"Authorization": auth},
                }));
            }
            Err(err) => {
                last_error = err;
                if attempt < MAX_RETRIES {
                    std::thread::sleep(retry_delay("", attempt));
                    continue;
                }
                return Err(format!("EmuMovies request failed: {last_error}"));
            }
        }
    }
    Err(format!(
        "EmuMovies request failed: {}",
        if last_error.is_empty() {
            "unknown error"
        } else {
            &last_error
        }
    ))
}

fn kind_limits(kind: &str) -> (usize, &'static [&'static str]) {
    match kind {
        "video_snap" | "video_theme" => (512 * 1024 * 1024, &["video/"]),
        "music" => (32 * 1024 * 1024, &["audio/", "application/ogg"]),
        "manual" => (64 * 1024 * 1024, &["application/pdf"]),
        _ => (64 * 1024 * 1024, &["image/"]),
    }
}

pub fn destination_for(candidate: &Value, destination_root: &Path) -> Result<PathBuf, String> {
    let kind = candidate
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("cover");
    let platform = slug(
        candidate
            .get("platform")
            .and_then(Value::as_str)
            .unwrap_or(""),
        "unknown-platform",
    );
    let name = slug(
        candidate.get("name").and_then(Value::as_str).unwrap_or(""),
        "unknown-game",
    );
    let ext = extension_for(
        candidate
            .get("content_type")
            .and_then(Value::as_str)
            .unwrap_or(""),
        candidate.get("url").and_then(Value::as_str).unwrap_or(""),
        kind,
    );
    let file_name = format!("{}{ext}", slug(kind, "media"));
    let dest = contained_path(
        destination_root,
        &["emumovies", &platform, &name, &file_name],
    )
    .map_err(|e| e.to_string())?;
    Ok(dest)
}

/// Stream one candidate to `<destination_root>/emumovies`, enforcing the
/// media-size and content-type limits for its kind.
pub fn download(candidate: &Value, destination_root: &Path) -> Result<String, String> {
    let url = candidate
        .get("url")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !HTTPS_RE.is_match(url) {
        return Err("EmuMovies media URLs must use HTTPS.".to_owned());
    }
    let kind = candidate
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("cover");
    if endpoint_kind(kind).is_none() {
        return Err(format!("Unsupported EmuMovies media kind: {kind}"));
    }
    let dest = destination_for(candidate, destination_root)?;
    let mut headers = vec![("User-Agent", "OpenBox/1".to_owned())];
    if let Some(auth) = candidate
        .get("headers")
        .and_then(|h| h.get("Authorization"))
        .and_then(Value::as_str)
        .map(str::trim)
        && auth.starts_with("Basic ")
    {
        headers.push(("Authorization", auth.to_owned()));
    }
    let (max_bytes, expected) = kind_limits(kind);
    download_file_sync(url, &dest, expected, max_bytes, 30, &headers)
        .map_err(|e| format!("EmuMovies download failed: {e}"))?;
    Ok(dest.to_string_lossy().into_owned())
}

pub fn download_emumovies_media(
    game: &Value,
    username: &str,
    password: &str,
    media_root: &Path,
    media_type: &str,
) -> Result<String, String> {
    let Some(canonical) = compat_canonical_kind(media_type) else {
        return Err(format!("Unsupported EmuMovies media type: {media_type}"));
    };
    let candidate = search(game, canonical, username, password)?;
    download(&candidate, media_root)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Canonical kinds the media queue worker (`media.rs`) and the manual route
    /// send, mirroring `KIND_MAP` in `pkg/parity/parity_emumovies.py`. Rust
    /// folds `box_front` into `cover` because both fill the same field.
    const CANONICAL_KINDS: &[&str] = &[
        "cover",
        "box_back",
        "box_spine",
        "box_3d",
        "screenshots",
        "title_screen",
        "banner",
        "cart_front",
        "cart_back",
        "disc",
        "clear_logo",
        "video_snap",
        "video_theme",
        "manual",
        "music",
    ];

    /// Endpoint spellings and library field names the manual route accepts.
    const ALIASES: &[&str] = &[
        "box",
        "boxfront",
        "box_front",
        "boxback",
        "boxspine",
        "box3d",
        "snap",
        "screenshot",
        "title",
        "titlescreen",
        "marquee",
        "cart",
        "cartfront",
        "cartback",
        "logo",
        "clearlogo",
        "video",
        "snapvideo",
    ];

    #[test]
    fn every_canonical_kind_reaches_an_endpoint_slug() {
        for kind in CANONICAL_KINDS {
            assert_eq!(compat_canonical_kind(kind), Some(*kind), "{kind}");
            assert!(
                endpoint_kind(kind).is_some(),
                "{kind} must map to an EmuMovies endpoint slug"
            );
        }
        assert_eq!(endpoint_kind("cover"), Some("box"));
        assert_eq!(endpoint_kind("screenshots"), Some("snap"));
        assert_eq!(endpoint_kind("video_theme"), Some("video"));
    }

    #[test]
    fn compat_aliases_resolve_to_canonical_kinds_not_endpoint_slugs() {
        let expected = [
            ("box", "cover"),
            ("boxfront", "cover"),
            ("box_front", "cover"),
            ("boxback", "box_back"),
            ("boxspine", "box_spine"),
            ("box3d", "box_3d"),
            ("snap", "screenshots"),
            ("screenshot", "screenshots"),
            ("title", "title_screen"),
            ("titlescreen", "title_screen"),
            ("marquee", "banner"),
            ("cart", "cart_front"),
            ("cartfront", "cart_front"),
            ("cartback", "cart_back"),
            ("logo", "clear_logo"),
            ("clearlogo", "clear_logo"),
            ("video", "video_snap"),
            ("snapvideo", "video_snap"),
        ];
        for (alias, canonical) in expected {
            assert_eq!(compat_canonical_kind(alias), Some(canonical), "{alias}");
        }
        for media_type in CANONICAL_KINDS.iter().chain(ALIASES) {
            let canonical =
                compat_canonical_kind(media_type).unwrap_or_else(|| panic!("{media_type}"));
            assert!(
                endpoint_kind(canonical).is_some(),
                "{media_type} -> {canonical} must reach an endpoint slug"
            );
        }
        assert_eq!(compat_canonical_kind(" Box "), Some("cover"));
    }

    #[test]
    fn type_field_accepts_exactly_the_provider_kinds() {
        assert_eq!(emumovies_type_field("box"), Some("cover"));
        assert_eq!(emumovies_type_field("boxfront"), Some("cover"));
        assert_eq!(emumovies_type_field("snap"), Some("screenshots"));
        assert_eq!(emumovies_type_field("screenshots"), Some("screenshots"));
        assert_eq!(emumovies_type_field("video"), Some("video_snap"));
        // Whatever the manual route accepts must also be resolvable, and the
        // field it fills is the canonical kind.
        for media_type in CANONICAL_KINDS.iter().chain(ALIASES) {
            assert_eq!(
                emumovies_type_field(media_type),
                compat_canonical_kind(media_type),
                "{media_type}"
            );
            assert!(emumovies_type_field(media_type).is_some(), "{media_type}");
        }
        for unsupported in [
            "fanart",
            "background",
            "icon",
            "advertisement",
            "hologram",
            "",
        ] {
            assert_eq!(emumovies_type_field(unsupported), None, "{unsupported}");
            assert_eq!(compat_canonical_kind(unsupported), None, "{unsupported}");
        }
    }

    #[test]
    fn media_fetch_limits_are_media_sized_not_the_probe_cap() {
        // Mirrors `MAX_BYTES_BY_KIND` in `pkg/parity/parity_emumovies.py`.
        assert_eq!(kind_limits("cover").0, 64 * 1024 * 1024);
        assert_eq!(kind_limits("manual").0, 64 * 1024 * 1024);
        assert_eq!(kind_limits("music").0, 32 * 1024 * 1024);
        assert_eq!(kind_limits("video_snap").0, 512 * 1024 * 1024);
        assert_eq!(kind_limits("video_theme").0, 512 * 1024 * 1024);
        // The search probe keeps a diagnostic excerpt, never the media limit.
        for kind in CANONICAL_KINDS {
            assert!(MAX_ERROR_EXCERPT < kind_limits(kind).0, "{kind}");
        }
    }

    /// PP-171: a half-written or corrupt file must not crash the state projection,
    /// and a blank password must keep the saved one.
    #[test]
    fn credentials_tolerate_corrupt_files_and_preserve_a_blank_password() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("emumovies.json");
        fs::write(&path, b"\xff\xfe not utf-8").unwrap();
        assert_eq!(
            load_emumovies_credentials(dir.path()),
            (String::new(), String::new())
        );
        fs::write(&path, br#"{"username": "u"}"#).unwrap();
        assert_eq!(
            load_emumovies_credentials(dir.path()),
            (String::new(), String::new())
        );

        save_emumovies_credentials(dir.path(), "user", "secret").unwrap();
        save_emumovies_credentials(dir.path(), "user", "   ").unwrap();
        assert_eq!(
            load_emumovies_credentials(dir.path()),
            ("user".to_owned(), "secret".to_owned())
        );
        save_emumovies_credentials(dir.path(), "user", "next").unwrap();
        assert_eq!(
            load_emumovies_credentials(dir.path()),
            ("user".to_owned(), "next".to_owned())
        );
    }

    /// PP-180: the search query string is not a file extension, and a 429 is a
    /// retryable status with a bounded `Retry-After`.
    #[test]
    fn extension_ignores_the_query_string_and_rate_limits_are_retryable() {
        let url = "https://api.emumovies.com/v1/media/box?system=PC&search=F.E.A.R";
        assert_eq!(
            extension_for("application/octet-stream", url, "cover"),
            ".jpg"
        );
        assert_eq!(extension_for("", url, "video_snap"), ".mp4");
        assert_eq!(
            extension_for(
                "",
                "https://api.emumovies.com/v1/media/box.png?x=1",
                "cover"
            ),
            ".png"
        );
        assert_eq!(
            retry_delay("3", 0),
            Duration::from_secs(3),
            "Retry-After is honored"
        );
        assert_eq!(
            retry_delay("9999", 0),
            Duration::from_secs_f64(MAX_RETRY_AFTER_SECS),
            "Retry-After is capped"
        );
        assert_eq!(retry_delay("", 1), Duration::from_secs(8));
    }

    #[test]
    fn unsupported_media_type_is_rejected_before_any_request() {
        let dir = tempfile::tempdir().unwrap();
        let err = download_emumovies_media(
            &json!({"name": "Game", "platform": "SNES"}),
            "user",
            "pass",
            dir.path(),
            "hologram",
        )
        .expect_err("unsupported media types must never reach the network");
        assert!(err.contains("Unsupported EmuMovies media type"), "{err}");
    }
}
