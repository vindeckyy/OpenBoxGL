//! Secure `.env` file discovery and allowlisted credential loading mirroring `env_config.py`.

use std::collections::{BTreeMap, HashSet};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use openbox_platform::{env_file_roots, expand_user, file_is_private};
use parking_lot::RwLock;

pub const ENV_FILE_ENV: &str = "OPENBOX_ENV_FILE";
pub const MAX_ENV_FILE_BYTES: u64 = 1024 * 1024;

pub const ENV_KEYS: &[&str] = &[
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENBOX_GITHUB_TOKEN",
    "IGDB_CLIENT_ID",
    "IGDB_CLIENT_SECRET",
    "RETROACHIEVEMENTS_USERNAME",
    "RA_USERNAME",
    "OPENBOX_RA_USERNAME",
    "RETROACHIEVEMENTS_API_KEY",
    "RA_API_KEY",
    "RETROACHIEVEMENTS_KEY",
    "OPENBOX_RA_API_KEY",
    "EMUMOVIES_USERNAME",
    "OPENBOX_EMUMOVIES_USERNAME",
    "EMUMOVIES_PASSWORD",
    "OPENBOX_EMUMOVIES_PASSWORD",
    "SCREENSCRAPER_USER",
    "OPENBOX_SCREENSCRAPER_USER",
    "SCREENSCRAPER_PASSWORD",
    "OPENBOX_SCREENSCRAPER_PASSWORD",
    "SCREENSCRAPER_DEV_ID",
    "OPENBOX_SCREENSCRAPER_DEV_ID",
    "SCREENSCRAPER_DEV_PASSWORD",
    "OPENBOX_SCREENSCRAPER_DEV_PASSWORD",
    "STEAMGRIDDB_API_KEY",
    "OPENBOX_STEAMGRIDDB_API_KEY",
    "STRIPE_SECRET_KEY",
    "OPENBOX_ALLOW_HTTP_WEBHOOKS",
    "OPENBOX_ALLOW_HTTP_GAMEYFIN",
];

static ENV_BOOTSTRAPPED: AtomicBool = AtomicBool::new(false);
static LOADED_DOTENV: std::sync::LazyLock<RwLock<BTreeMap<String, String>>> =
    std::sync::LazyLock::new(|| RwLock::new(BTreeMap::new()));
/// `.env` files whose allowlisted keys have already been merged into `LOADED_DOTENV`.
///
/// Tracking individual files (instead of one global "bootstrapped" bit) keeps a
/// credential lookup that ran with no data directory from suppressing a later
/// `<data_dir>/.env` load, while still reading every file at most once.
static LOADED_ENV_FILES: std::sync::LazyLock<RwLock<HashSet<PathBuf>>> =
    std::sync::LazyLock::new(|| RwLock::new(HashSet::new()));

fn secure_env_file(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    meta.file_type().is_file() && file_is_private(&meta) && meta.len() <= MAX_ENV_FILE_BYTES
}

/// Find the byte offset of the quote closing a quoted value, or `None` when the
/// value is unterminated.
///
/// A backslash escapes the following character inside double-quoted values, so
/// `PASSWORD="foo\"bar"` keeps the escaped quote in the value instead of ending
/// the value at it. Single-quoted values are taken literally, matching
/// `python-dotenv`.
fn closing_quote_offset(raw: &str, quote: char) -> Option<usize> {
    let mut chars = raw.char_indices().skip(1);
    while let Some((offset, ch)) = chars.next() {
        if quote == '"' && ch == '\\' {
            chars.next();
            continue;
        }
        if ch == quote {
            return Some(offset);
        }
    }
    None
}

/// Resolve the `\"` and `\\` escapes dotenv allows inside double-quoted values.
/// Any other backslash sequence is preserved verbatim so Windows paths in a
/// value survive parsing.
fn unescape_double_quoted(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut chars = raw.chars();
    while let Some(ch) = chars.next() {
        if ch != '\\' {
            out.push(ch);
            continue;
        }
        match chars.next() {
            Some('"') => out.push('"'),
            Some('\\') => out.push('\\'),
            Some(other) => {
                out.push('\\');
                out.push(other);
            }
            None => out.push('\\'),
        }
    }
    out
}

pub fn parse_env_line(raw: &str) -> Option<(String, String)> {
    let line = raw.trim();
    if line.is_empty() || line.starts_with('#') {
        return None;
    }
    let (raw_key, raw_val) = line.split_once('=')?;
    let mut key = raw_key.trim();
    if let Some(rest) = key.strip_prefix("export")
        && rest.starts_with(char::is_whitespace)
    {
        key = rest.trim();
    }
    let mut val = raw_val.trim();
    let quote = val.chars().next().filter(|&c| c == '\'' || c == '"');
    let parsed_val = match quote.and_then(|q| closing_quote_offset(val, q).map(|end| (q, end))) {
        Some((q, end)) => {
            let inner = &val[1..end];
            if q == '"' {
                unescape_double_quoted(inner)
            } else {
                inner.to_owned()
            }
        }
        None => {
            if quote.is_some() {
                val = &val[1..];
            }
            let mut cutoff = val.len();
            let bytes = val.as_bytes();
            for (i, ch) in val.char_indices() {
                if ch == '#' && i > 0 && bytes[i - 1].is_ascii_whitespace() {
                    cutoff = i;
                    break;
                }
            }
            val[..cutoff].trim().to_owned()
        }
    };
    if key.is_empty()
        || key.starts_with(|c: char| c.is_ascii_digit())
        || !key.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
        || parsed_val.contains('\0')
    {
        return None;
    }
    Some((key.to_owned(), parsed_val))
}

/// Load allowlisted keys from a single private `.env` file without unsafe `std::env::set_var`.
/// Values are merged into our thread-safe `LOADED_DOTENV` overlay (process env always takes priority).
pub fn load_dotenv(path: &Path) -> BTreeMap<String, String> {
    let expanded = expand_user(path);
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    }
    let Ok(mut file) = opts.open(&expanded) else {
        return BTreeMap::new();
    };
    let Ok(meta) = file.metadata() else {
        return BTreeMap::new();
    };
    if !meta.is_file() || !file_is_private(&meta) || meta.len() > MAX_ENV_FILE_BYTES {
        return BTreeMap::new();
    }
    let mut buf = Vec::new();
    if file
        .by_ref()
        .take(MAX_ENV_FILE_BYTES + 1)
        .read_to_end(&mut buf)
        .is_err()
        || (buf.len() as u64) > MAX_ENV_FILE_BYTES
    {
        return BTreeMap::new();
    }
    let Ok(text) = String::from_utf8(buf) else {
        return BTreeMap::new();
    };
    let mut found = BTreeMap::new();
    let mut overlay = LOADED_DOTENV.write();
    for line in text.lines() {
        if let Some((key, val)) = parse_env_line(line) {
            if !ENV_KEYS.contains(&key.as_str()) {
                continue;
            }
            found.insert(key.clone(), val.clone());
            overlay.entry(key).or_insert(val);
        }
    }
    found
}

pub fn discover_env_files(extra_roots: &[&Path]) -> Vec<PathBuf> {
    let mut files = Vec::new();
    let mut seen = HashSet::new();
    if let Ok(explicit) = env::var(ENV_FILE_ENV) {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() {
            let cand = expand_user(Path::new(trimmed));
            if secure_env_file(&cand) {
                seen.insert(cand.clone());
                files.push(cand);
            }
        }
    }
    let mut roots: Vec<PathBuf> = extra_roots.iter().map(|p| expand_user(p)).collect();
    roots.extend(env_file_roots());
    for root in roots {
        let cand = root.join(".env");
        if !seen.contains(&cand) && secure_env_file(&cand) {
            seen.insert(cand.clone());
            files.push(cand);
        }
    }
    files
}

pub fn bootstrap_env(data_dir: Option<&Path>) {
    let mut extra: Vec<&Path> = Vec::new();
    if let Some(d) = data_dir {
        extra.push(d);
        if let Some(p) = d.parent() {
            extra.push(p);
        }
    }
    // Filter under the lock so concurrent bootstraps never load a file twice.
    let pending: Vec<PathBuf> = {
        let mut loaded = LOADED_ENV_FILES.write();
        discover_env_files(&extra)
            .into_iter()
            .filter(|path| loaded.insert(path.clone()))
            .collect()
    };
    for path in pending {
        load_dotenv(&path);
    }
    ENV_BOOTSTRAPPED.store(true, Ordering::Release);
}

pub fn ensure_env_loaded(data_dir: Option<&Path>) {
    // A bare bootstrap (no data directory) must not suppress a later
    // `<data_dir>/.env` load, so any call carrying a data directory re-runs the
    // (idempotent) bootstrap; already-loaded files are skipped inside it.
    if data_dir.is_some() || !ENV_BOOTSTRAPPED.load(Ordering::Acquire) {
        bootstrap_env(data_dir);
    }
}

pub fn env_value(names: &[&str]) -> String {
    for &name in names {
        if let Ok(val) = env::var(name) {
            let t = val.trim();
            if !t.is_empty() {
                return t.to_owned();
            }
        }
        if let Some(val) = LOADED_DOTENV.read().get(name) {
            let t = val.trim();
            if !t.is_empty() {
                return t.to_owned();
            }
        }
    }
    String::new()
}

pub fn github_token_from_env() -> String {
    ensure_env_loaded(None);
    env_value(&["GITHUB_TOKEN", "GH_TOKEN", "OPENBOX_GITHUB_TOKEN"])
}

pub fn retroachievements_from_env() -> Option<(String, String)> {
    ensure_env_loaded(None);
    let user = env_value(&[
        "RETROACHIEVEMENTS_USERNAME",
        "RA_USERNAME",
        "OPENBOX_RA_USERNAME",
    ]);
    let key = env_value(&[
        "RETROACHIEVEMENTS_API_KEY",
        "RA_API_KEY",
        "RETROACHIEVEMENTS_KEY",
        "OPENBOX_RA_API_KEY",
    ]);
    if !user.is_empty() && !key.is_empty() {
        Some((user, key))
    } else {
        None
    }
}

pub fn emumovies_from_env() -> Option<(String, String)> {
    ensure_env_loaded(None);
    let user = env_value(&["EMUMOVIES_USERNAME", "OPENBOX_EMUMOVIES_USERNAME"]);
    let pass = env_value(&["EMUMOVIES_PASSWORD", "OPENBOX_EMUMOVIES_PASSWORD"]);
    if !user.is_empty() && !pass.is_empty() {
        Some((user, pass))
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_env_line_matches_python_value_rules() {
        assert_eq!(
            parse_env_line("TOKEN=abc # note"),
            Some(("TOKEN".to_owned(), "abc".to_owned()))
        );
        assert_eq!(
            parse_env_line("PASSWORD=p#ss"),
            Some(("PASSWORD".to_owned(), "p#ss".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=\"a b\" # note"),
            Some(("KEY".to_owned(), "a b".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=\"a # b\""),
            Some(("KEY".to_owned(), "a # b".to_owned()))
        );
        assert_eq!(
            parse_env_line("PASSWORD=\"abc'\""),
            Some(("PASSWORD".to_owned(), "abc'".to_owned()))
        );
        assert_eq!(
            parse_env_line("PASSWORD='say \"hi\"'"),
            Some(("PASSWORD".to_owned(), "say \"hi\"".to_owned()))
        );
        assert_eq!(
            parse_env_line("PASSWORD=it's #note"),
            Some(("PASSWORD".to_owned(), "it's".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=''"),
            Some(("KEY".to_owned(), String::new()))
        );
        assert_eq!(
            parse_env_line("export GITHUB_TOKEN=abc"),
            Some(("GITHUB_TOKEN".to_owned(), "abc".to_owned()))
        );
        assert_eq!(
            parse_env_line("export  RA_API_KEY=\"k e y\""),
            Some(("RA_API_KEY".to_owned(), "k e y".to_owned()))
        );
        assert_eq!(
            parse_env_line("exported_KEY=x"),
            Some(("exported_KEY".to_owned(), "x".to_owned()))
        );
    }

    #[test]
    fn parse_env_line_honours_escaped_quotes_in_double_quoted_values() {
        // The escaped quote must not end the value (it used to yield `foo\`).
        assert_eq!(
            parse_env_line("PASSWORD=\"foo\\\"bar\""),
            Some(("PASSWORD".to_owned(), "foo\"bar".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=\"a\\\"b\" # note"),
            Some(("KEY".to_owned(), "a\"b".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=\"say \\\"hi\\\" twice\""),
            Some(("KEY".to_owned(), "say \"hi\" twice".to_owned()))
        );
        // A Windows path keeps its single backslashes, and `\\` collapses to one.
        assert_eq!(
            parse_env_line("KEY=\"C:\\Users\\me\""),
            Some(("KEY".to_owned(), "C:\\Users\\me".to_owned()))
        );
        assert_eq!(
            parse_env_line("KEY=\"C:\\\\temp\""),
            Some(("KEY".to_owned(), "C:\\temp".to_owned()))
        );
        // Single-quoted values stay literal.
        assert_eq!(
            parse_env_line("KEY='a\\\"b'"),
            Some(("KEY".to_owned(), "a\\\"b".to_owned()))
        );
        // An unterminated quoted value falls back to the unquoted rules.
        assert_eq!(
            parse_env_line("KEY=\"unterminated"),
            Some(("KEY".to_owned(), "unterminated".to_owned()))
        );
    }

    #[test]
    fn ensure_env_loaded_still_reads_data_dir_after_a_bare_bootstrap() {
        let dir = tempfile::tempdir().expect("tempdir");
        let data_dir = dir.path().join("data");
        fs::create_dir_all(&data_dir).expect("data dir");
        let env_file = data_dir.join(".env");
        fs::write(&env_file, "SCREENSCRAPER_DEV_ID=data-dir-dev\n").expect(".env file");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&env_file, fs::Permissions::from_mode(0o600)).expect("chmod");
        }
        // Ambient configuration would make the assertion meaningless.
        if env::var("SCREENSCRAPER_DEV_ID").is_ok() {
            return;
        }

        // A credential lookup that runs before the data directory is known must
        // not latch the bootstrap and hide `<data_dir>/.env`.
        ensure_env_loaded(None);
        assert!(
            ENV_BOOTSTRAPPED.load(Ordering::Acquire),
            "a bare bootstrap should mark the environment loaded"
        );
        assert!(
            !LOADED_ENV_FILES.read().contains(&env_file),
            "the data-dir .env must not be part of a bare bootstrap"
        );
        ensure_env_loaded(Some(&data_dir));
        assert!(
            LOADED_ENV_FILES.read().contains(&env_file),
            "ensure_env_loaded(Some(dir)) must load <dir>/.env after a bare bootstrap"
        );
        assert_eq!(
            LOADED_DOTENV.read().get("SCREENSCRAPER_DEV_ID"),
            Some(&"data-dir-dev".to_owned())
        );
    }

    #[test]
    fn loaded_env_file_set_deduplicates_paths() {
        // Discovery can hand back the same path twice (an explicit
        // `OPENBOX_ENV_FILE` that is also a root's `.env`); only the first
        // occurrence may be read.
        let dir = tempfile::tempdir().expect("tempdir");
        let env_file = dir.path().join(".env");
        let pending: Vec<PathBuf> = {
            let mut loaded = LOADED_ENV_FILES.write();
            [env_file.clone(), env_file.clone()]
                .into_iter()
                .filter(|path| loaded.insert(path.clone()))
                .collect()
        };
        assert_eq!(pending, vec![env_file.clone()]);
        LOADED_ENV_FILES.write().remove(&env_file);
    }

    #[test]
    fn bootstrap_env_loads_a_file_at_most_once() {
        let dir = tempfile::tempdir().expect("tempdir");
        let data_dir = dir.path().join("data");
        fs::create_dir_all(&data_dir).expect("data dir");
        let env_file = data_dir.join(".env");
        fs::write(&env_file, "STRIPE_SECRET_KEY=boot\n").expect(".env file");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&env_file, fs::Permissions::from_mode(0o600)).expect("chmod");
        }
        if env::var("STRIPE_SECRET_KEY").is_ok()
            || LOADED_DOTENV.read().contains_key("STRIPE_SECRET_KEY")
        {
            return;
        }

        bootstrap_env(Some(&data_dir));
        assert!(LOADED_ENV_FILES.read().contains(&env_file));
        assert_eq!(
            LOADED_DOTENV.read().get("STRIPE_SECRET_KEY"),
            Some(&"boot".to_owned())
        );

        // Rewriting the file must not be re-read: every file loads at most once.
        fs::write(&env_file, "STRIPE_SECRET_KEY=again\n").expect("rewrite .env");
        bootstrap_env(Some(&data_dir));
        assert_eq!(
            LOADED_DOTENV.read().get("STRIPE_SECRET_KEY"),
            Some(&"boot".to_owned())
        );
    }
}
