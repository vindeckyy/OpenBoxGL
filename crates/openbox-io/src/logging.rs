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
    // Seeking into the middle of a line can slice off the key half of a
    // credential (`token=` before the window) and the value would then reach a
    // shared crash report unredacted. Drop the partial first line.
    let body = if start > 0 {
        match buf.iter().position(|b| *b == b'\n') {
            Some(idx) => &buf[idx + 1..],
            None => &[][..],
        }
    } else {
        &buf[..]
    };
    redact_log_text(&String::from_utf8_lossy(body))
}

/// Serializes rotation and the append itself.
///
/// `openbox.log` is written from every tracing thread. Two callers inside the
/// rotation chain rename the same files, double-rotating and overwriting the
/// backups; on Windows a second handle open during the rename fails with
/// `ERROR_SHARING_VIOLATION` and rotation never recovers.
static LOG_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Append a redacted line to `openbox.log`, rotating up to `BACKUP_COUNT` files at `MAX_LOG_BYTES`.
pub fn append_diagnostic_line(data_dir: &Path, level: &str, message: &str) {
    let _guard = LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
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
    let mut open = OpenOptions::new();
    open.create(true).append(true);
    // The log carries diagnostic detail about the user's machine; create it
    // owner-only rather than with the default umask, so it is never 0644 even
    // for the moment before `set_mode` runs.
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        open.mode(0o600);
    }
    if let Ok(mut f) = open.open(&path) {
        let _ = crate::fs::set_mode(&path, 0o600);
        let now = jiff::Timestamp::now();
        let clean = redact_log_text(message);
        let _ = writeln!(f, "{now} {level} openbox: {clean}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "openbox-log-{tag}-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    // RC-29: rotation ran unsynchronized on every tracing thread.
    #[test]
    fn concurrent_appends_rotate_once_per_threshold() {
        let dir = temp_dir("rotate");
        // Pre-fill past the threshold so the first append rotates.
        fs::write(dir.join(LOG_FILE), vec![b'x'; MAX_LOG_BYTES as usize]).expect("seed log");
        let mut handles = Vec::new();
        for index in 0..16 {
            let dir = dir.clone();
            handles.push(std::thread::spawn(move || {
                for line in 0..4 {
                    append_diagnostic_line(&dir, "INFO", &format!("worker {index} line {line}"));
                }
            }));
        }
        for handle in handles {
            handle.join().expect("join");
        }
        // A double rotation loses a backup and leaves `openbox.log.2` empty.
        assert!(
            dir.join(format!("{LOG_FILE}.1")).exists(),
            "the rotated backup is missing"
        );
        // Every append lands somewhere: one seed file plus 64 new lines.
        let mut lines = 0usize;
        let mut current_name = LOG_FILE.to_owned();
        let mut index = 1;
        loop {
            let path = dir.join(&current_name);
            let Ok(text) = fs::read_to_string(&path) else {
                break;
            };
            lines += text.lines().count();
            if index > BACKUP_COUNT {
                break;
            }
            current_name = format!("{LOG_FILE}.{index}");
            index += 1;
        }
        assert!(
            lines >= 64,
            "appends were lost to a double rotation: {lines}"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn a_new_log_is_owner_only() {
        use std::os::unix::fs::PermissionsExt;

        let dir = temp_dir("perms");
        append_diagnostic_line(&dir, "INFO", "hello");
        let mode = fs::metadata(dir.join(LOG_FILE))
            .expect("log metadata")
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(
            mode, 0o600,
            "openbox.log must not be created world-readable"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    // RC-29: a window that starts mid-line can cut a secret's key prefix off.
    #[test]
    fn a_tail_window_never_starts_mid_line() {
        let dir = temp_dir("tail");
        // A line written before redaction ran (or by a crash that bypassed the
        // handler) reaches the reader verbatim, as `read_diagnostic_log` exists
        // to catch it.
        let first = "2026-01-01T00:00:00Z INFO openbox: token=super-secret-value\n";
        let text = format!("{first}2026-01-01T00:00:01Z INFO openbox: second line\n");
        fs::write(dir.join(LOG_FILE), &text).expect("seed log");

        // The window starts after `token=` but before the value, so the partial
        // first line holds a secret whose key prefix is outside the window.
        let value_at = first.find("super-secret-value").expect("secret");
        let start = value_at - 4;
        let tail = read_diagnostic_log(&dir, text.len() - start);
        assert!(tail.contains("second line"), "{tail}");
        assert!(
            !tail.contains("super-secret-value"),
            "the redaction window exposed a secret: {tail}"
        );
        let _ = fs::remove_dir_all(&dir);
    }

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
