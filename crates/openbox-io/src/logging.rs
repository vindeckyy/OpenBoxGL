//! Local diagnostic logging with secret redaction mirroring `openbox_logging.py`.

use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use regex::Regex;

pub const LOG_FILE: &str = "openbox.log";
pub const MAX_LOG_BYTES: u64 = 2 * 1024 * 1024;
pub const BACKUP_COUNT: usize = 4;

// Key names are matched by suffix, not by an exact quoted form: persisted
// settings use prefixed keys (gameyfin_password, obs_websocket_password,
// ra_key) that a bare "password" pattern never matched.
const SECRET_WORDS: &str = r"(?:token|password|passwd|secret|api[_-]?key|apikey|authorization|client[_-]?secret|ra[_-]?key|session[_-]?key|access[_-]?key)";

static BEARER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+").expect("bearer re"));
static JSON_SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r#"(?i)("(?:[a-z0-9_.-]*{SECRET_WORDS})"\s*:\s*")[^"]*""#
    ))
    .expect("json secret re")
});
// A quoted value may contain spaces; the unquoted pattern below stops at the
// first space and used to leave the tail of the secret in the log.
static QUOTED_SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    // Two patterns instead of a backreference (the regex crate rejects both
    // look-around and backreferences); the quote is captured so the
    // redaction keeps a JSON body parseable.
    Regex::new(&format!(
        r#"(?i)(['"]?(?:[a-z0-9_.-]*{SECRET_WORDS})['"]?\s*[:=]\s*)(")[^"]*""#
    ))
    .expect("quoted secret re")
});
static QUOTED_SECRET_SINGLE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r#"(?i)(['"]?(?:[a-z0-9_.-]*{SECRET_WORDS})['"]?\s*[:=]\s*)(')[^']*'"#
    ))
    .expect("quoted single secret re")
});
static PYTHON_SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(
        r#"(?i)(['"]?(?:[a-z0-9_.-]*{SECRET_WORDS})['"]?\s*[:=]\s*)(?:bearer\s+)?([^\s,}}\]"']+)"#
    ))
    .expect("python secret re")
});
static SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)(token|password|passwd|secret|api[_-]?key|authorization|client[_-]?secret|ra[\s_-]*(?:api[\s_-]*)?key)([=:]\s*)(?:bearer\s+)?([^\s,&"']+)"#,
    )
    .expect("secret re")
});
// RetroAchievements carries its web API key as ?y=<key>, which none of the
// key= patterns above match.
static QUERY_SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)([?&;](?:y|token|key|api[_-]?key|apikey)=)[^&\s'"]+"#)
        .expect("query secret re")
});

/// Redact bearer tokens, JSON secrets, and key=value credentials from log text.
pub fn redact_log_text(input: &str) -> String {
    let s1 = BEARER_RE.replace_all(input, "${1}<redacted>");
    let s2 = JSON_SECRET_RE.replace_all(&s1, "${1}<redacted>\"");
    let s3 = QUOTED_SECRET_RE.replace_all(&s2, "${1}${2}<redacted>\"");
    let s3 = QUOTED_SECRET_SINGLE_RE.replace_all(&s3, "${1}${2}<redacted>'");
    let s4 = PYTHON_SECRET_RE.replace_all(&s3, "${1}<redacted>");
    let s5 = QUERY_SECRET_RE.replace_all(&s4, "${1}<redacted>");
    SECRET_RE
        .replace_all(&s5, "${1}${2}<redacted>")
        .into_owned()
}

pub fn diagnostic_log_path(data_dir: &Path) -> PathBuf {
    data_dir.join(LOG_FILE)
}

pub fn read_diagnostic_log(data_dir: &Path, limit: usize) -> String {
    let path = diagnostic_log_path(data_dir);
    let Ok(mut file) = File::open(&path) else {
        return "No diagnostic log has been written yet.".to_owned();
    };
    let Ok(len) = file.seek(SeekFrom::End(0)) else {
        return "No diagnostic log has been written yet.".to_owned();
    };
    let start = len.saturating_sub(limit as u64);
    let _ = file.seek(SeekFrom::Start(start));
    let mut buf = Vec::new();
    if file.read_to_end(&mut buf).is_err() {
        return "No diagnostic log has been written yet.".to_owned();
    }
    redact_log_text(&String::from_utf8_lossy(&buf))
}

/// Append a redacted line to `openbox.log`, rotating up to `BACKUP_COUNT` files at `MAX_LOG_BYTES`.
pub fn append_diagnostic_line(data_dir: &Path, level: &str, message: &str) {
    let path = diagnostic_log_path(data_dir);
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if fs::metadata(&path).map(|m| m.len()).unwrap_or(0) >= MAX_LOG_BYTES {
        for idx in (1..=BACKUP_COUNT).rev() {
            let dst = data_dir.join(format!("{LOG_FILE}.{idx}"));
            let src = if idx == 1 {
                path.clone()
            } else {
                data_dir.join(format!("{LOG_FILE}.{}", idx - 1))
            };
            if src.exists() {
                let _ = fs::rename(&src, &dst);
            }
        }
    }
    if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
        // The log carries diagnostic detail about the user's machine; keep it
        // owner-only instead of the default umask (0644).
        let _ = crate::fs::set_mode(&path, 0o600);
        let now = jiff::Timestamp::now();
        let clean = redact_log_text(message);
        let _ = writeln!(f, "{now} {level} openbox: {clean}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prefixed_and_query_secrets_are_redacted() {
        for (raw, secret) in [
            (r#"{"gameyfin_password": "hunter2 secret"}"#, "hunter2"),
            (
                r#"{"obs_websocket_password": "pw with spaces"}"#,
                "with spaces",
            ),
            (r#"{"ra_key": "abc123"}"#, "abc123"),
            ("ra_key=abc123", "abc123"),
            (
                "https://retroachievements.org/API/API_GetUserProfile.php?u=me&y=SECRETKEY",
                "SECRETKEY",
            ),
            ("token=supersecret-value", "supersecret-value"),
            ("Authorization: Bearer abc.def", "abc.def"),
        ] {
            let cleaned = redact_log_text(raw);
            assert!(!cleaned.contains(secret), "{raw} -> {cleaned}");
            assert!(cleaned.contains("<redacted>"), "{raw} -> {cleaned}");
        }
        // A JSON body stays parseable after redaction.
        let cleaned = redact_log_text(r#"{"ra_key": "abc123", "name": "kit"}"#);
        assert_eq!(cleaned, r#"{"ra_key": "<redacted>", "name": "kit"}"#);
    }
}
