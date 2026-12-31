//! Bundled stock CSS themes, sound sidecars, native background color, and user theme import
//! (`stock_themes.py` + `handlers/extensions.py` theme helpers).

use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::LazyLock;

use openbox_io::atomic_write_text;
use openbox_platform::{expand_user, user_symlink_component};
use regex::Regex;
use serde_json::{Map, Value, json};

pub const STOCK_MARKER: &str = "/* OpenBox Stock Theme";
pub const NATIVE_BACKGROUND_FILE: &str = "native-background";
pub const DEFAULT_NATIVE_BACKGROUND: &str = "#0F0E0C";
pub const THEME_ASSET_LIMIT: u64 = 20 * 1024 * 1024;
pub const THEME_AUDIO_EXTENSIONS: &[&str] = &[".ogg", ".mp3", ".wav"];
const THEME_SOUND_KEYS: &[&str] = &["move", "select", "back"];

static VERSION_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^/\* OpenBox Stock Theme v(\d+):").unwrap());
static THEME_BG_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"--bg\s*:\s*(#[0-9a-fA-F]{6})\b").unwrap());

pub fn stock_theme_sources(app_root: &Path) -> Vec<PathBuf> {
    let mut dir = app_root.join("themes");
    if !dir.is_dir()
        && let Some(parent) = app_root.parent()
        && parent.join("themes").is_dir()
    {
        dir = parent.join("themes");
    }
    let Ok(rd) = fs::read_dir(&dir) else {
        return Vec::new();
    };
    let mut files: Vec<PathBuf> = rd
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            p.is_file()
                && p.extension()
                    .and_then(|e| e.to_str())
                    .is_some_and(|e| e.eq_ignore_ascii_case("css"))
        })
        .collect();
    files.sort();
    files
}

pub fn is_stock_theme(path: &Path) -> bool {
    let Ok(bytes) = fs::read(path) else {
        return false;
    };
    let head = String::from_utf8_lossy(&bytes[..bytes.len().min(120)]);
    head.trim_start().starts_with(STOCK_MARKER)
}

fn stock_version(path: &Path) -> Option<u32> {
    let bytes = fs::read(path).ok()?;
    let head = String::from_utf8_lossy(&bytes[..bytes.len().min(120)]);
    let trimmed = head.trim_start();
    Some(
        VERSION_RE
            .captures(trimmed)
            .and_then(|c| c.get(1))
            .and_then(|m| m.as_str().parse::<u32>().ok())
            .unwrap_or(0),
    )
}

pub fn ensure_stock_themes(destination: &Path, app_root: &Path) -> Vec<String> {
    let _ = fs::create_dir_all(destination);
    let mut installed = Vec::new();
    for source in stock_theme_sources(app_root) {
        let Some(fname) = source.file_name() else {
            continue;
        };
        let target = destination.join(fname);
        if target.exists() && !is_stock_theme(&target) {
            continue;
        }
        if target.exists()
            && stock_version(&target).unwrap_or(0) >= stock_version(&source).unwrap_or(0)
        {
            continue;
        }
        if fs::copy(&source, &target).is_ok() {
            let sidecar = source.with_extension("json");
            if sidecar.is_file() {
                let _ = fs::copy(&sidecar, target.with_extension("json"));
            }
            if let Some(stem) = target.file_stem().and_then(|s| s.to_str()) {
                installed.push(stem.to_owned());
            }
        }
    }
    installed
}

pub fn theme_folder(name: &str, data_parent: &Path, app_root: &Path) -> Option<PathBuf> {
    let clean = Path::new(name).file_stem()?.to_str()?;
    if clean.is_empty() || clean != name {
        return None;
    }
    for folder in [data_parent.join("themes"), app_root.join("themes")] {
        if folder.join(format!("{clean}.css")).is_file() {
            return Some(folder);
        }
    }
    None
}

/// Reject a theme stylesheet that can reach another host.
///
/// The old check was `contains("@import") && contains("http")`, which a protocol-relative
/// `@import url("//evil.example/a.css")`, a CSS escape (`@\\69 mport`), or a plain
/// `background: url(https://...)` all walked straight past. A local theme needs no
/// `@import` and no remote asset at all, so both are refused outright.
fn theme_css_remote_reference(text: &str) -> Option<&'static str> {
    // CSS escapes are stripped first: `@\\69 mport` and `ur\\6c (...)` mean `@import` and
    // `url(` once a browser decodes them.
    let mut decoded = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\\' {
            let mut hex = String::new();
            while hex.len() < 6 && chars.peek().is_some_and(|n| n.is_ascii_hexdigit()) {
                if let Some(n) = chars.next() {
                    hex.push(n);
                }
            }
            if !hex.is_empty() {
                if let Some(ch) = u32::from_str_radix(&hex, 16).ok().and_then(char::from_u32) {
                    decoded.push(ch);
                }
                // A single trailing whitespace after a hex escape is part of the escape.
                if chars.peek().is_some_and(|n| n.is_ascii_whitespace()) {
                    chars.next();
                }
                continue;
            }
            if let Some(escaped) = chars.next() {
                decoded.push(escaped);
            }
            continue;
        }
        decoded.push(c);
    }
    // Strip CSS /* ... */ comments before scanning so `url(/*c*/"https://...")`
    // cannot bypass prefix checks (NEW-RHD-10).
    let mut uncommented = String::with_capacity(decoded.len());
    let mut chars = decoded.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '/' && chars.peek() == Some(&'*') {
            chars.next();
            while let Some(c) = chars.next() {
                if c == '*' && chars.peek() == Some(&'/') {
                    chars.next();
                    break;
                }
            }
            uncommented.push(' ');
        } else {
            uncommented.push(ch);
        }
    }
    let lowered = uncommented.to_lowercase();
    if lowered.contains("@import") {
        return Some("Theme CSS may not use @import.");
    }
    let mut rest = lowered.as_str();
    while let Some(idx) = rest.find("url(") {
        let tail = &rest[idx + 4..];
        let arg = tail.trim_start();
        // `url("...")`, `url('...')` and bare `url(...)` are all valid CSS.
        let quote = arg.chars().next().filter(|c| *c == '"' || *c == '\'');
        let body = quote.map_or(arg, |_| &arg[1..]);
        let taken = match quote {
            Some(q) => body.find(q).unwrap_or(body.len()),
            None => body
                .find(|c: char| c == ')' || c == ';' || c.is_whitespace())
                .unwrap_or(body.len()),
        };
        let target = body[..taken].trim();
        if target.starts_with("//")
            || target.starts_with("http://")
            || target.starts_with("https://")
            || target.starts_with("ftp://")
            || target.starts_with("data:")
        {
            return Some("Theme CSS may not reference remote or inline assets.");
        }
        rest = &body[taken.min(body.len())..];
    }
    None
}

pub fn theme_relative_audio(value: Option<&Value>) -> String {
    let text = value.and_then(Value::as_str).unwrap_or("").trim();
    if text.is_empty() || text.len() > 300 {
        return String::new();
    }
    // Normalize the separator *before* validating: on Linux `..\\..\\secret.ogg` is a
    // single `Normal` component, so the check passed and the result was rewritten into
    // `../../secret.ogg`. Replace first, then judge the normalized string.
    let normalized = text.replace('\\', "/");
    if normalized.starts_with('/') || normalized.starts_with("//") {
        return String::new();
    }
    // A Windows drive or an alternate data stream (`C:/...`, `x:`) is absolute there.
    if normalized.as_bytes().get(1).is_some_and(|b| *b == b':') {
        return String::new();
    }
    let cand = Path::new(&normalized);
    if cand.is_absolute()
        || cand.components().any(|c| {
            matches!(
                c,
                Component::ParentDir | Component::RootDir | Component::Prefix(_)
            )
        })
    {
        return String::new();
    }
    let ext = cand
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| format!(".{}", e.to_lowercase()))
        .unwrap_or_default();
    if !THEME_AUDIO_EXTENSIONS.contains(&ext.as_str()) {
        return String::new();
    }
    normalized
}

pub fn theme_sound_config(folder: &Path, name: &str) -> Value {
    let sidecar = folder.join(format!("{name}.json"));
    let Ok(meta) = fs::metadata(&sidecar) else {
        return json!({"music": "", "sounds": {}});
    };
    if !meta.is_file() || meta.len() > 64 * 1024 {
        return json!({"music": "", "sounds": {}});
    }
    let Ok(raw_text) = fs::read_to_string(&sidecar) else {
        return json!({"music": "", "sounds": {}});
    };
    let Ok(Value::Object(raw)) = serde_json::from_str::<Value>(&raw_text) else {
        return json!({"music": "", "sounds": {}});
    };
    let music = theme_relative_audio(raw.get("music"));
    let mut sounds = Map::new();
    if let Some(rs) = raw.get("sounds").and_then(Value::as_object) {
        for key in THEME_SOUND_KEYS {
            let rel = theme_relative_audio(rs.get(*key));
            if !rel.is_empty() {
                sounds.insert((*key).to_owned(), Value::String(rel));
            }
        }
    }
    json!({"music": music, "sounds": sounds})
}

pub fn write_native_background(theme_name: &str, data_parent: &Path, app_root: &Path) -> String {
    let mut color = DEFAULT_NATIVE_BACKGROUND.to_owned();
    let stem = Path::new(theme_name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("");
    if !stem.is_empty() {
        for folder in [data_parent.join("themes"), app_root.join("themes")] {
            let p = folder.join(format!("{stem}.css"));
            if !p.is_file() {
                continue;
            }
            if let Ok(text) = fs::read_to_string(&p)
                && let Some(caps) = THEME_BG_RE.captures(&text)
                && let Some(m) = caps.get(1)
            {
                color = m.as_str().to_lowercase();
            }
            break;
        }
    }
    let _ = atomic_write_text(
        &data_parent.join(NATIVE_BACKGROUND_FILE),
        &format!("{color}\n"),
        0o644,
    );
    color
}

pub fn import_theme_file(source_raw: &str, data_parent: &Path) -> Result<String, String> {
    let source = expand_user(Path::new(source_raw));
    let is_css = source
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("css"));
    if !source.is_file() || !is_css {
        return Err("Theme path must point to a CSS file.".to_owned());
    }
    if user_symlink_component(&source).is_some() {
        return Err("Theme path may not contain symlinks.".to_owned());
    }
    let size = fs::metadata(&source)
        .map_err(|_| "Could not inspect theme file.".to_owned())?
        .len();
    if size > 256 * 1024 {
        return Err("Theme file is too large (max 256 KiB).".to_owned());
    }
    let text =
        fs::read_to_string(&source).map_err(|_| "Theme file is not valid UTF-8 CSS.".to_owned())?;
    if let Some(reason) = theme_css_remote_reference(&text) {
        return Err(reason.to_owned());
    }
    if text.len() > 256 * 1024 {
        return Err("Theme file is too large (max 256 KiB).".to_owned());
    }
    let fname = source
        .file_name()
        .ok_or_else(|| "Theme path must point to a CSS file.".to_owned())?;
    let dest = data_parent.join("themes").join(fname);
    if fs::symlink_metadata(&dest)
        .ok()
        .is_some_and(|m| m.file_type().is_symlink())
    {
        return Err("Theme destination may not be a symlink.".to_owned());
    }
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    fs::copy(&source, &dest).map_err(|e| e.to_string())?;
    Ok(dest
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn audio(value: &str) -> String {
        theme_relative_audio(Some(&Value::String(value.to_owned())))
    }

    #[test]
    fn backslash_traversal_is_rejected_not_rewritten() {
        // RH-155: on Linux `..\..\secret.ogg` is one `Normal` component, so the check
        // passed and the result was rewritten into `../../secret.ogg`.
        for bad in [
            r"..\..\secret.ogg",
            r"..\secret.ogg",
            r"sub\..\..\secret.ogg",
            "/etc/secret.ogg",
            r"C:\Windows\secret.ogg",
            "..\\..\\secret.MP3",
        ] {
            assert_eq!(audio(bad), "", "{bad} must be rejected");
        }
        assert_eq!(audio("theme.ogg"), "theme.ogg");
        assert_eq!(audio(r"sub\theme.ogg"), "sub/theme.ogg");
        assert_eq!(audio("../theme.ogg"), "");
        assert_eq!(audio("notes.txt"), "");
    }

    #[test]
    fn remote_css_references_are_refused() {
        // RH-155: `contains("@import") && contains("http")` missed protocol-relative
        // imports, CSS escapes, and remote `url(...)` inside any other declaration.
        for css in [
            "@import url(\"https://evil.example/a.css\");",
            "@import url(\"//evil.example/a.css\");",
            "@import 'local.css';",
            r"@\69 mport url('//evil.example/a.css');",
            "body { background: url(https://evil.example/a.png); }",
            ".x { background: url(\"//evil.example/a.png\"); }",
            "@font-face { src: url(http://evil.example/f.woff2); }",
        ] {
            assert!(
                theme_css_remote_reference(css).is_some(),
                "{css} must be refused"
            );
        }
        for css in [
            "body { background: url(theme/backdrop.png); }",
            "@media (prefers-color-scheme: dark) { body { color: #fff; } }",
            ":root { --accent: #ff8800; }",
        ] {
            assert!(
                theme_css_remote_reference(css).is_none(),
                "{css} must be accepted"
            );
        }
    }
}
