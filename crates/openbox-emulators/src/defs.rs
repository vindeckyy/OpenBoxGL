//! Pure-Rust YAML emulator registry (all 44 `emulator_defs/*.yaml`),
//! launch resolution (5-level precedence), RetroArch core override, and ROM scan helpers.
//! Mirrors `pkg/parity/parity_emulator_defs.py`.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use openbox_platform::{
    IS_LINUX, IS_MACOS, IS_WINDOWS, expand_user, flatpak_app_installed, home_dir, join_command,
    libretro_core_filename, libretro_system_core_dir, resolve_native_executable, split_command,
    which,
};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha1::{Digest, Sha1};

use crate::settings::{apply_to_command, canonical_emulator_id, is_managed};
use crate::tokens::{apply_tokens, build_launch_args, path_parent, validate_startup_args};

pub const SCHEMA_VERSION: u32 = 2;
pub const RETROARCH_CORE_CHOICE_KEY: &str = "retroarch_core";
pub const RETROARCH_CORE_TOKEN: &str = "{retroarch_core}";
pub const RETROARCH_FLATPAK_APP_ID: &str = "org.libretro.RetroArch";
pub const AMBIGUOUS_DISC_EXTENSIONS: &[&str] =
    &[".bin", ".cue", ".iso", ".chd", ".ciso", ".pbp", ".wad"];

static CORE_FILE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*_libretro\.(?:so|dylib|dll)$").unwrap()
});

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct StateConfig {
    pub kind: String,
    pub template: Vec<String>,
    pub capture: Vec<String>,
    pub glob: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct Adapter {
    pub adapter_id: String,
    pub emulator_id: String,
    pub label: String,
    pub platform: String,
    pub extensions: Vec<String>,
    pub native_exe: Option<String>,
    pub native_exe_windows: Option<String>,
    pub native_exe_macos: Option<String>,
    pub flatpak_app_id: Option<String>,
    pub startup_args: Vec<String>,
    pub recommended: bool,
    pub priority: i32,
    pub executable_patterns: Vec<String>,
    pub schema_version: u32,
    pub retroarch_core: String,
    pub bios_path: Option<String>,
    pub bios_sha1: Option<String>,
    pub firmware_path: Option<String>,
    pub firmware_sha1: Option<String>,
    pub core_path: Option<String>,
    pub state: StateConfig,
}

pub fn valid_core_name(name: &str) -> bool {
    CORE_FILE_RE.is_match(name)
}

fn core_choice(raw: Option<&str>) -> String {
    let text = raw.unwrap_or("").trim();
    if valid_core_name(text) {
        text.to_owned()
    } else {
        String::new()
    }
}

fn strip_yaml_comment(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for ch in line.chars() {
        if let Some(q) = quote {
            out.push(ch);
            if q == '"' && !escaped && ch == '\\' {
                escaped = true;
                continue;
            }
            if !escaped && ch == q {
                quote = None;
            }
            escaped = false;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            escaped = false;
            out.push(ch);
        } else if ch == '#' {
            break;
        } else {
            out.push(ch);
        }
    }
    out
}

fn unquote_yaml(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.len() >= 2 && trimmed.starts_with('"') && trimmed.ends_with('"') {
        let inner = &trimmed[1..trimmed.len() - 1];
        let mut out = String::with_capacity(inner.len());
        let mut chars = inner.chars();
        while let Some(ch) = chars.next() {
            if ch == '\\' {
                match chars.next() {
                    Some('"') => out.push('"'),
                    Some('\\') => out.push('\\'),
                    Some('n') => out.push('\n'),
                    Some('t') => out.push('\t'),
                    Some(other) => {
                        out.push('\\');
                        out.push(other);
                    }
                    None => out.push('\\'),
                }
            } else {
                out.push(ch);
            }
        }
        return out;
    }
    if trimmed.len() >= 2 && trimmed.starts_with('\'') && trimmed.ends_with('\'') {
        return trimmed[1..trimmed.len() - 1].replace("''", "'");
    }
    trimmed.to_owned()
}

fn split_unquoted_once(s: &str, delim: char) -> Option<(&str, &str)> {
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for (idx, ch) in s.char_indices() {
        if let Some(q) = quote {
            if q == '"' && !escaped && ch == '\\' {
                escaped = true;
                continue;
            }
            if !escaped && ch == q {
                quote = None;
            }
            escaped = false;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            escaped = false;
        } else if ch == delim {
            return Some((&s[..idx], &s[idx + ch.len_utf8()..]));
        }
    }
    None
}

fn parse_inline_list(raw: &str) -> Option<Vec<Value>> {
    let trimmed = raw.trim();
    if !trimmed.starts_with('[') || !trimmed.ends_with(']') {
        return None;
    }
    let inner = trimmed[1..trimmed.len() - 1].trim();
    if inner.is_empty() {
        return Some(Vec::new());
    }
    let mut items = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for ch in inner.chars() {
        if let Some(q) = quote {
            cur.push(ch);
            if q == '"' && !escaped && ch == '\\' {
                escaped = true;
                continue;
            }
            if !escaped && ch == q {
                quote = None;
            }
            escaped = false;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            escaped = false;
            cur.push(ch);
        } else if ch == ',' {
            let s = unquote_yaml(&cur);
            if !s.is_empty() {
                items.push(Value::String(s));
            }
            cur.clear();
        } else {
            cur.push(ch);
        }
    }
    let tail = unquote_yaml(&cur);
    if !tail.is_empty() {
        items.push(Value::String(tail));
    }
    Some(items)
}

fn parse_inline_map(raw: &str) -> Option<Map<String, Value>> {
    let trimmed = raw.trim();
    if !trimmed.starts_with('{') || !trimmed.ends_with('}') {
        return None;
    }
    let inner = trimmed[1..trimmed.len() - 1].trim();
    let mut out = Map::new();
    if inner.is_empty() {
        return Some(out);
    }
    let mut parts: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for ch in inner.chars() {
        if let Some(q) = quote {
            cur.push(ch);
            if q == '"' && !escaped && ch == '\\' {
                escaped = true;
                continue;
            }
            if !escaped && ch == q {
                quote = None;
            }
            escaped = false;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            escaped = false;
            cur.push(ch);
        } else if ch == ',' {
            parts.push(std::mem::take(&mut cur));
        } else {
            cur.push(ch);
        }
    }
    if !cur.trim().is_empty() {
        parts.push(cur);
    }
    for part in parts {
        if let Some((k, v)) = split_unquoted_once(&part, ':') {
            let key = unquote_yaml(k.trim());
            if !key.is_empty() {
                out.insert(key, parse_yaml_scalar(v));
            }
        }
    }
    Some(out)
}

fn parse_yaml_scalar(raw: &str) -> Value {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed == "null" || trimmed == "~" {
        return Value::Null;
    }
    if trimmed == "true" {
        return Value::Bool(true);
    }
    if trimmed == "false" {
        return Value::Bool(false);
    }
    if let Some(list) = parse_inline_list(trimmed) {
        return Value::Array(list);
    }
    if let Some(map) = parse_inline_map(trimmed) {
        return Value::Object(map);
    }
    if !(trimmed.starts_with('"') || trimmed.starts_with('\''))
        && let Ok(n) = trimmed.parse::<i64>()
    {
        return Value::from(n);
    }
    Value::String(unquote_yaml(trimmed))
}

/// `key: value` -> `(key, value)` when *text* is a block mapping, else `None`.
///
/// A YAML block mapping needs whitespace (or end of input) after the colon, so
/// `C:\games\ps3` stays one scalar while `path: /games/ps3` splits — the same
/// rule PyYAML follows. Without it a `- path: /games/ps3` list item comes back
/// as the string `"path: /games/ps3"` and every consumer drops the entry.
fn split_yaml_block_mapping(text: &str) -> Option<(String, String)> {
    let mut quote: Option<char> = None;
    let mut escaped = false;
    for (idx, ch) in text.char_indices() {
        if let Some(q) = quote {
            if q == '"' && !escaped && ch == '\\' {
                escaped = true;
                continue;
            }
            if !escaped && ch == q {
                quote = None;
            }
            escaped = false;
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            escaped = false;
        } else if ch == ':' {
            let next = text[idx + ch.len_utf8()..].chars().next();
            if next.is_none_or(|c| c == ' ' || c == '\t') {
                let key = unquote_yaml(text[..idx].trim());
                if key.is_empty() {
                    return None;
                }
                return Some((key, text[idx + ch.len_utf8()..].trim().to_owned()));
            }
        }
    }
    None
}

/// One `- ...` list item: a `key: value` mapping, or a plain scalar.
fn parse_yaml_list_item(raw: &str) -> Value {
    match split_yaml_block_mapping(raw) {
        Some((key, value)) => {
            let mut map = Map::new();
            map.insert(key, parse_yaml_scalar(&value));
            Value::Object(map)
        }
        None => parse_yaml_scalar(raw),
    }
}

/// Pure-Rust YAML subset parser handling all OpenBox `emulator_defs/*.yaml` constructs
/// (top-level scalars, inline lists/maps, indented `- item` lists — including one-line
/// `- key: value` mappings — and one-level nested maps including lists inside nested map
/// keys like `state.template` / `state.glob`).
pub fn parse_yaml_def(text: &str) -> Result<Map<String, Value>, String> {
    let mut data: Map<String, Value> = Map::new();
    let mut current_key: Option<String> = None;
    let mut current_subkey: Option<String> = None;

    for raw_line in text.lines() {
        let cleaned = strip_yaml_comment(raw_line);
        let trimmed = cleaned.trim();
        if trimmed.is_empty() {
            continue;
        }
        let indent = cleaned
            .chars()
            .take_while(|c| *c == ' ' || *c == '\t')
            .count();
        if indent == 0 {
            current_subkey = None;
            // Split on the first unquoted `:` *before* deciding whether this is a block
            // key: `label: RetroArch:` is a scalar whose value happens to end with a
            // colon, and `strip_suffix(':')` used to swallow it as a nested block key.
            if let Some((key, v)) = split_yaml_block_mapping(trimmed) {
                if v.trim().is_empty() {
                    data.insert(key.clone(), Value::Null);
                    current_key = Some(key);
                } else {
                    data.insert(key, parse_yaml_scalar(&v));
                    current_key = None;
                }
            }
            continue;
        }
        let Some(ref top) = current_key else {
            continue;
        };
        if let Some(item_raw) = trimmed.strip_prefix("- ") {
            let item = parse_yaml_list_item(item_raw);
            if let Some(ref sub) = current_subkey {
                if let Some(Value::Object(map)) = data.get_mut(top) {
                    match map.get_mut(sub) {
                        Some(Value::Array(arr)) => arr.push(item),
                        _ => {
                            map.insert(sub.clone(), Value::Array(vec![item]));
                        }
                    }
                }
            } else {
                match data.get_mut(top) {
                    Some(Value::Array(arr)) => arr.push(item),
                    _ => {
                        data.insert(top.clone(), Value::Array(vec![item]));
                    }
                }
            }
        } else if let Some((subkey, sv)) = split_yaml_block_mapping(trimmed) {
            if !data.get(top).is_some_and(Value::is_object) {
                data.insert(top.clone(), Value::Object(Map::new()));
            }
            if let Some(Value::Object(map)) = data.get_mut(top) {
                if sv.trim().is_empty() {
                    map.insert(subkey.clone(), Value::Null);
                    current_subkey = Some(subkey);
                } else {
                    map.insert(subkey, parse_yaml_scalar(&sv));
                    current_subkey = None;
                }
            }
        }
    }
    Ok(data)
}

fn val_as_str_opt(v: Option<&Value>) -> Option<String> {
    match v {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                Some(t.to_owned())
            }
        }
        Some(Value::Number(n)) => Some(n.to_string()),
        Some(Value::Bool(b)) => Some(b.to_string()),
        _ => None,
    }
}

fn val_as_bool(v: Option<&Value>, default: bool) -> bool {
    match v {
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => matches!(
            s.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        Some(Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
        _ => default,
    }
}

fn val_as_i32(v: Option<&Value>, default: i32) -> i32 {
    match v {
        Some(Value::Number(n)) => n.as_i64().map(|x| x as i32).unwrap_or(default),
        Some(Value::String(s)) => s.trim().parse::<i32>().unwrap_or(default),
        _ => default,
    }
}

fn val_as_str_list(v: Option<&Value>) -> Vec<String> {
    match v {
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(|x| match x {
                Value::String(s) => Some(s.clone()),
                Value::Number(n) => Some(n.to_string()),
                Value::Bool(b) => Some(b.to_string()),
                _ => None,
            })
            .collect(),
        Some(Value::String(s)) if !s.trim().is_empty() => vec![s.trim().to_owned()],
        _ => Vec::new(),
    }
}

fn split_state_args(v: Option<&Value>) -> Vec<String> {
    match v {
        None | Some(Value::Null) => Vec::new(),
        Some(Value::Array(_)) => val_as_str_list(v),
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                Vec::new()
            } else {
                split_command(t)
                    .unwrap_or_else(|_| t.split_whitespace().map(str::to_owned).collect())
            }
        }
        _ => Vec::new(),
    }
}

fn normalize_state(raw: Option<&Value>, adapter_id: &str) -> Result<StateConfig, String> {
    let Some(val) = raw else {
        return Ok(StateConfig {
            kind: "none".to_owned(),
            ..Default::default()
        });
    };
    if val.is_null() || val.as_str() == Some("") {
        return Ok(StateConfig {
            kind: "none".to_owned(),
            ..Default::default()
        });
    }
    let Some(obj) = val.as_object() else {
        return Err(format!(
            "Adapter {adapter_id} state block must be a mapping."
        ));
    };
    let kind = obj
        .get("kind")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("none")
        .to_owned();
    if !matches!(
        kind.as_str(),
        "retroarch" | "adapter-cli" | "config-override" | "none"
    ) {
        return Err(format!("Adapter {adapter_id} invalid state.kind: {kind}"));
    }
    let template = split_state_args(obj.get("template"));
    let capture = split_state_args(obj.get("capture"));
    let glob = match obj.get("glob") {
        Some(Value::String(s)) => s
            .replace(',', " ")
            .split_whitespace()
            .map(str::to_owned)
            .collect(),
        other => val_as_str_list(other),
    };
    if kind == "none" && (!template.is_empty() || !capture.is_empty()) {
        return Err(format!(
            "Adapter {adapter_id} kind 'none' must not declare state args."
        ));
    }
    let mut combined = template.clone();
    combined.extend(capture.iter().cloned());
    let invalid = validate_startup_args(&combined);
    if !invalid.is_empty() {
        return Err(format!(
            "Adapter {adapter_id} state args contain unknown tokens: {}",
            invalid.join(", ")
        ));
    }
    Ok(StateConfig {
        kind,
        template,
        capture,
        glob,
    })
}

pub fn normalize_adapter(raw: &Map<String, Value>) -> Result<Adapter, String> {
    let adapter_id = val_as_str_opt(raw.get("adapter_id").or_else(|| raw.get("id")))
        .ok_or_else(|| "Adapter requires adapter_id.".to_owned())?;
    let emulator_id = val_as_str_opt(raw.get("emulator_id").or_else(|| raw.get("flatpak")))
        .ok_or_else(|| "Adapter requires emulator_id.".to_owned())?;
    let platform = val_as_str_opt(raw.get("platform"))
        .ok_or_else(|| "Adapter requires platform.".to_owned())?;

    let extensions: Vec<String> = val_as_str_list(raw.get("extensions"))
        .into_iter()
        .map(|e| e.to_ascii_lowercase().trim_start_matches('.').to_owned())
        .collect();
    let native_exe = val_as_str_opt(raw.get("native_exe").or_else(|| raw.get("native")));
    let native_exe_windows = val_as_str_opt(
        raw.get("native_exe_windows")
            .or_else(|| raw.get("native_windows")),
    );
    let macos_declared = raw.contains_key("native_exe_macos") || raw.contains_key("native_macos");
    let native_exe_macos = if macos_declared {
        Some(
            val_as_str_opt(
                raw.get("native_exe_macos")
                    .or_else(|| raw.get("native_macos")),
            )
            .unwrap_or_default(),
        )
    } else {
        None
    };
    let flatpak_app_id = if IS_LINUX {
        val_as_str_opt(raw.get("flatpak_app_id").or_else(|| raw.get("flatpak")))
    } else {
        None
    };

    let mut startup_args = if raw.get("startup_args").is_some_and(Value::is_array) {
        val_as_str_list(raw.get("startup_args"))
    } else if let Some(s) = val_as_str_opt(raw.get("startup")) {
        split_command(&s).unwrap_or_else(|_| s.split_whitespace().map(str::to_owned).collect())
    } else {
        vec!["{path}".to_owned()]
    };
    if IS_WINDOWS && raw.get("startup_args_windows").is_some_and(Value::is_array) {
        let win_args = val_as_str_list(raw.get("startup_args_windows"));
        if !win_args.is_empty() {
            startup_args = win_args;
        }
    }
    let invalid = validate_startup_args(&startup_args);
    if !invalid.is_empty() {
        return Err(format!(
            "Adapter {adapter_id} startup_args contains unknown tokens: {}",
            invalid.join(", ")
        ));
    }
    let retroarch_core = core_choice(raw.get("retroarch_core").and_then(Value::as_str));
    if startup_args.iter().any(|a| a == RETROARCH_CORE_TOKEN) && retroarch_core.is_empty() {
        return Err(format!(
            "Adapter {adapter_id} uses {RETROARCH_CORE_TOKEN} without a valid retroarch_core."
        ));
    }
    let mut core_path = val_as_str_opt(raw.get("core_path"));
    if core_path.is_none() {
        core_path = core_path_from_startup_args(&startup_args, &retroarch_core);
    }

    Ok(Adapter {
        label: val_as_str_opt(raw.get("label").or_else(|| raw.get("name")))
            .unwrap_or_else(|| adapter_id.clone()),
        state: normalize_state(raw.get("state"), &adapter_id)?,
        adapter_id,
        emulator_id,
        platform,
        extensions,
        native_exe,
        native_exe_windows,
        native_exe_macos,
        flatpak_app_id,
        startup_args,
        recommended: val_as_bool(raw.get("recommended"), true),
        priority: val_as_i32(raw.get("priority"), 100),
        executable_patterns: val_as_str_list(raw.get("executable_patterns")),
        schema_version: val_as_i32(raw.get("schema_version"), SCHEMA_VERSION as i32) as u32,
        retroarch_core,
        bios_path: val_as_str_opt(raw.get("bios_path").or_else(|| raw.get("bios"))),
        bios_sha1: val_as_str_opt(raw.get("bios_sha1")).map(|s| s.to_ascii_lowercase()),
        firmware_path: val_as_str_opt(raw.get("firmware_path")),
        firmware_sha1: val_as_str_opt(raw.get("firmware_sha1")).map(|s| s.to_ascii_lowercase()),
        core_path,
    })
}

/// The core a definition's `-L` argument loads, or `None` when it loads none.
///
/// Definitions name their core once, in `retroarch_core`, and put
/// `{retroarch_core}` where the path goes, so a definition that uses the token
/// still has a concrete core path once the token is expanded. Without this the
/// health check saw no core at all and reported every RetroArch adapter green.
pub fn core_path_from_startup_args(
    startup_args: &[String],
    retroarch_core: &str,
) -> Option<String> {
    for idx in 0..startup_args.len().saturating_sub(1) {
        if startup_args[idx] != "-L" {
            continue;
        }
        let candidate = startup_args[idx + 1].as_str();
        if candidate == RETROARCH_CORE_TOKEN {
            let core = core_choice(Some(retroarch_core));
            if core.is_empty() {
                continue;
            }
            return Some(format!(
                "{}{}",
                libretro_system_core_dir(),
                libretro_core_filename(&core)
            ));
        }
        // Windows definitions name the core next to the executable
        // (`{EmulatorDir}\\cores\\x_libretro.dll`) or by UNC/drive path;
        // all of those are concrete core paths, not bare filenames.
        if candidate.starts_with('/')
            || candidate.starts_with('\\')
            || candidate.starts_with("{EmulatorDir}")
            || Path::new(candidate).is_absolute()
        {
            return Some(candidate.to_owned());
        }
    }
    None
}

pub fn resolved_startup_args(adapter: &Adapter) -> Vec<String> {
    let sys_dir = libretro_system_core_dir();
    adapter
        .startup_args
        .iter()
        .map(|arg| {
            if arg == RETROARCH_CORE_TOKEN && !adapter.retroarch_core.is_empty() {
                format!(
                    "{sys_dir}{}",
                    libretro_core_filename(&adapter.retroarch_core)
                )
            } else {
                arg.clone()
            }
        })
        .collect()
}

pub fn adapter_executable(adapter: &Adapter) -> String {
    let native = adapter.native_exe.as_deref().unwrap_or("");
    if IS_WINDOWS
        && let Some(win) = adapter.native_exe_windows.as_deref()
        && !win.is_empty()
    {
        return win.to_owned();
    }
    if IS_MACOS && let Some(mac) = adapter.native_exe_macos.as_deref() {
        return mac.to_owned();
    }
    native.to_owned()
}

pub fn load_adapters_from_dirs(dirs: &[PathBuf]) -> Vec<Adapter> {
    let mut adapters = Vec::new();
    let mut seen_files = HashSet::new();
    let mut claimed_ids = HashSet::new();

    for folder in dirs {
        if !folder.is_dir() {
            continue;
        }
        let Ok(rd) = fs::read_dir(folder) else {
            continue;
        };
        let mut yaml_paths: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("yaml"))
            .collect();
        yaml_paths.sort();
        for path in yaml_paths {
            let Some(fname) = path.file_name().map(|n| n.to_string_lossy().into_owned()) else {
                continue;
            };
            if seen_files.contains(&fname) {
                continue;
            }
            let Ok(text) = fs::read_to_string(&path) else {
                continue;
            };
            let Ok(parsed) = parse_yaml_def(&text) else {
                continue;
            };
            let Ok(adapter) = normalize_adapter(&parsed) else {
                continue;
            };
            seen_files.insert(fname);
            if claimed_ids.insert(adapter.adapter_id.clone()) {
                adapters.push(adapter);
            }
        }
    }
    adapters
}

pub fn definition_search_dirs(root_dir: &Path, data_dir: Option<&Path>) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    if let Some(dd) = data_dir {
        dirs.push(dd.join("emulator_defs"));
    }
    dirs.push(root_dir.join("emulator_defs"));
    dirs
}

pub fn load_adapters(root_dir: &Path, data_dir: Option<&Path>) -> Vec<Adapter> {
    load_adapters_from_dirs(&definition_search_dirs(root_dir, data_dir))
}

/// Does a declared BIOS/firmware path satisfy its pinned SHA-1?
///
/// A declaration may point at a directory (RPCS3's `dev_flash` is unpacked
/// firmware hundreds of files deep) or at a single file. `parity_emulator_defs`
/// hashes only the file case and asks a directory to be non-empty; a directory
/// cannot be hashed at all, so pinning a SHA-1 to one made the check
/// unsatisfiable and the two backends disagreed.
fn declared_path_ok(path: &Path, expected_sha1: Option<&str>) -> bool {
    let expanded = expand_user(path);
    if !expanded.exists() {
        return false;
    }
    if expanded.is_dir() {
        return fs::read_dir(&expanded).is_ok_and(|mut entries| entries.next().is_some());
    }
    let Some(expected) = expected_sha1.map(str::trim).filter(|v| !v.is_empty()) else {
        return true;
    };
    match fs::read(&expanded) {
        Ok(bytes) => {
            let actual = hex::encode(Sha1::digest(&bytes));
            actual.eq_ignore_ascii_case(expected)
        }
        Err(_) => false,
    }
}

pub fn load_definitions(root_dir: &Path, data_dir: Option<&Path>) -> Vec<Value> {
    load_adapters(root_dir, data_dir)
        .into_iter()
        .map(|a| {
            let startup_args = resolved_startup_args(&a);
            json!({
                "id": a.adapter_id,
                "name": a.label,
                "extensions": a.extensions,
                "platforms": [a.platform],
                "startup": join_command(&startup_args),
                "startup_args": startup_args,
                "executable_patterns": a.executable_patterns,
                "flatpak": a.flatpak_app_id.as_deref().unwrap_or(""),
                "native": adapter_executable(&a),
                "emulator_id": a.emulator_id,
                "emulator_def": a.adapter_id,
                "state": a.state,
            })
        })
        .collect()
}

pub fn load_registry(root_dir: &Path, data_dir: Option<&Path>, health: bool) -> Value {
    let adapters = load_adapters(root_dir, data_dir);
    let schema_version = adapters
        .first()
        .map(|a| a.schema_version)
        .unwrap_or(SCHEMA_VERSION);
    let out: Vec<Value> = adapters
        .into_iter()
        .map(|a| {
            let startup_args = resolved_startup_args(&a);
            let mut obj = json!({
                "adapter_id": a.adapter_id,
                "emulator_id": a.emulator_id,
                "label": a.label,
                "platform": a.platform,
                "extensions": a.extensions,
                "native_exe": a.native_exe,
                "flatpak_app_id": a.flatpak_app_id,
                "startup_args": startup_args,
                "recommended": a.recommended,
                "priority": a.priority,
                "state": a.state,
            });
            if health && let Some(map) = obj.as_object_mut() {
                let bios_ok = a
                    .bios_path
                    .as_deref()
                    .map(|p| declared_path_ok(Path::new(p), a.bios_sha1.as_deref()))
                    .unwrap_or(true);
                let fw_ok = a
                    .firmware_path
                    .as_deref()
                    .map(|p| declared_path_ok(Path::new(p), a.firmware_sha1.as_deref()))
                    .unwrap_or(true);
                // A declared core path is only one of the places RetroArch
                // loads a core from, so a missing literal must not report an
                // installed core as broken; no declared core means nothing to
                // verify (dolphin, pcsx2, and the Windows {EmulatorDir} defs).
                let core_ok = match a.core_path.as_deref().map(str::trim) {
                    None | Some("") => true,
                    Some(_) => retroarch_core_file(&a).is_some_and(|p| p.is_file()),
                };
                map.insert("bios_ok".into(), Value::Bool(bios_ok));
                map.insert("firmware_ok".into(), Value::Bool(fw_ok));
                map.insert("core_ok".into(), Value::Bool(core_ok));
                if let Some(p) = &a.bios_path {
                    map.insert("bios_path".into(), Value::String(p.clone()));
                    map.insert(
                        "bios_sha1".into(),
                        a.bios_sha1
                            .clone()
                            .map(Value::String)
                            .unwrap_or(Value::Null),
                    );
                }
                if let Some(p) = &a.firmware_path {
                    map.insert("firmware_path".into(), Value::String(p.clone()));
                    map.insert(
                        "firmware_sha1".into(),
                        a.firmware_sha1
                            .clone()
                            .map(Value::String)
                            .unwrap_or(Value::Null),
                    );
                }
                if let Some(p) = &a.core_path {
                    map.insert("core_path".into(), Value::String(p.clone()));
                }
            }
            obj
        })
        .collect();
    json!({
        "schema_version": schema_version,
        "adapters": out,
    })
}

pub fn build_emulators_map(adapters: &[Adapter]) -> BTreeMap<String, Value> {
    let mut map: BTreeMap<String, Value> = BTreeMap::new();
    for a in adapters {
        let name = a.label.split(" (").next().unwrap_or(&a.label).to_owned();
        let exe = adapter_executable(a);
        let entry = map.entry(a.emulator_id.clone()).or_insert_with(|| {
            json!({
                "name": name,
                "native": exe,
                "profiles": {},
            })
        });
        if entry["native"].as_str().unwrap_or("").is_empty() && !exe.is_empty() {
            entry["native"] = Value::String(exe);
        }
        if let Some(profiles) = entry["profiles"].as_object_mut() {
            profiles.insert(
                a.platform.clone(),
                Value::String(join_command(&resolved_startup_args(a))),
            );
        }
    }
    map
}

pub fn build_platform_emulators(adapters: &[Adapter]) -> BTreeMap<String, Vec<(String, String)>> {
    let mut out: BTreeMap<String, Vec<(String, String)>> = BTreeMap::new();
    for a in adapters {
        let list = out.entry(a.platform.clone()).or_default();
        if !list.iter().any(|(id, _)| id == &a.emulator_id) {
            let name = a.label.split(" (").next().unwrap_or(&a.label).to_owned();
            list.push((a.emulator_id.clone(), name));
        }
    }
    out
}

fn sort_adapters_by_priority(adapters: &[Adapter]) -> Vec<&Adapter> {
    let mut sorted: Vec<&Adapter> = adapters.iter().collect();
    sorted.sort_by(|a, b| {
        (!a.recommended)
            .cmp(&!b.recommended)
            .then_with(|| a.priority.cmp(&b.priority))
            .then_with(|| a.adapter_id.cmp(&b.adapter_id))
    });
    sorted
}

pub fn build_platform_by_extension(adapters: &[Adapter]) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for a in sort_adapters_by_priority(adapters) {
        for ext in &a.extensions {
            out.entry(format!(".{ext}"))
                .or_insert_with(|| a.platform.clone());
        }
    }
    out
}

/// The declared extension a file name ends with, longest match first.
///
/// A definition may declare a compound extension ("p8.png" for an exported
/// PICO-8 cartridge), and `Path::extension()` only ever returns the last
/// component, so a plain `extension()` lookup never matched one. Longest-first
/// also keeps a declared "p8" from swallowing ".p8.png" and a plain "png"
/// cover image from matching a cartridge.
pub fn match_extension(name: &str, extensions: &HashSet<String>) -> Option<String> {
    let lower = name.to_ascii_lowercase();
    let mut best: Option<String> = None;
    for (index, character) in lower.char_indices() {
        if character != '.' {
            continue;
        }
        let suffix = &lower[index + 1..];
        if suffix.is_empty() {
            continue;
        }
        if extensions.contains(suffix)
            && best
                .as_ref()
                .is_none_or(|current| suffix.len() > current.len())
        {
            best = Some(suffix.to_owned());
        }
    }
    best
}

/// The file name without the extended suffix it matched ("a.p8.png" -> "a").
pub fn stem_for_extension(name: &str, extension: Option<&str>) -> String {
    match extension {
        Some(ext) if name.len() > ext.len() + 1 => name[..name.len() - ext.len() - 1].to_owned(),
        _ => Path::new(name)
            .file_stem()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default(),
    }
}

pub fn find_adapter<'a>(
    adapters: &'a [Adapter],
    adapter_id: &str,
    emulator_id: &str,
) -> Option<&'a Adapter> {
    let aid = adapter_id.trim();
    if !aid.is_empty()
        && let Some(found) = adapters.iter().find(|a| a.adapter_id == aid)
    {
        return Some(found);
    }
    let eid = emulator_id.trim();
    if !eid.is_empty() {
        let matches: Vec<&Adapter> = adapters.iter().filter(|a| a.emulator_id == eid).collect();
        if matches.len() == 1 {
            return Some(matches[0]);
        }
    }
    None
}

/// Memoized `flatpak info <app>` probe, held for `FLATPAK_PROBE_TTL`.
///
/// The probe spawns a process and `detect_adapter_prefix` runs per adapter per
/// resolution, so a short window keeps the cost off the launch path while a
/// Flatpak installed mid-session still shows up (PP-234).
fn flatpak_app_installed_cached(app_id: &str) -> bool {
    use std::sync::{Mutex, OnceLock};
    use std::time::Instant;

    const FLATPAK_PROBE_TTL: std::time::Duration = std::time::Duration::from_secs(30);
    static CACHE: OnceLock<Mutex<HashMap<String, (Instant, bool)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    let now = Instant::now();
    if let Ok(guard) = cache.lock()
        && let Some((at, installed)) = guard.get(app_id)
        && now.duration_since(*at) < FLATPAK_PROBE_TTL
    {
        return *installed;
    }
    let installed = flatpak_app_installed(app_id);
    if let Ok(mut guard) = cache.lock() {
        guard.insert(app_id.to_owned(), (now, installed));
    }
    installed
}

pub fn detect_adapter_prefix(adapter: &Adapter) -> Vec<String> {
    if IS_MACOS && adapter.native_exe_macos.as_deref() == Some("") {
        return Vec::new();
    }
    let native = adapter_executable(adapter);
    if !native.is_empty()
        && let Some(resolved) = resolve_native_executable(&native)
    {
        return vec![resolved];
    }
    if IS_LINUX
        && let Some(fp) = adapter.flatpak_app_id.as_deref()
        && !fp.is_empty()
        && which("flatpak").is_some()
        // `which("flatpak")` only proves the tool is installed, not the app: a
        // `flatpak run` prefix for an app that is not installed let
        // `detect_adapter_for_platform` prefer it over a later working adapter
        // (PP-234).
        && flatpak_app_installed_cached(fp)
    {
        return vec!["flatpak".to_owned(), "run".to_owned(), fp.to_owned()];
    }
    let mut patterns = adapter.executable_patterns.clone();
    if IS_WINDOWS
        && let Some(win) = &adapter.native_exe_windows
        && !win.is_empty()
    {
        patterns.insert(0, win.clone());
    }
    for pat in patterns {
        if let Some(found) = which(&pat) {
            return vec![found.to_string_lossy().into_owned()];
        }
    }
    Vec::new()
}

pub fn detect_adapter_for_platform<'a>(
    adapters: &'a [Adapter],
    platform: &str,
) -> Option<&'a Adapter> {
    let mut cands: Vec<&Adapter> = adapters.iter().filter(|a| a.platform == platform).collect();
    cands.sort_by(|a, b| {
        (!a.recommended)
            .cmp(&!b.recommended)
            .then_with(|| a.priority.cmp(&b.priority))
            .then_with(|| a.adapter_id.cmp(&b.adapter_id))
    });
    cands
        .into_iter()
        .find(|a| !detect_adapter_prefix(a).is_empty())
}

pub fn retroarch_flatpak_core_dir(home: Option<&Path>) -> PathBuf {
    let base = home
        .map(Path::to_path_buf)
        .or_else(home_dir)
        .unwrap_or_else(|| PathBuf::from("."));
    base.join(".var")
        .join("app")
        .join(RETROARCH_FLATPAK_APP_ID)
        .join("config")
        .join("retroarch")
        .join("cores")
}

/// Every directory RetroArch may keep its libretro cores in on this host.
///
/// The system core directory is not the same everywhere: Fedora and the other
/// 64-bit RPM distributions use `/usr/lib64/libretro`, and a Flatpak or
/// per-user RetroArch keeps its cores under the user's config. Checking only
/// the Debian/Arch path reported an installed core as missing (IN-25).
pub fn retroarch_core_dirs() -> Vec<PathBuf> {
    retroarch_core_dirs_for(home_dir().as_deref())
}

fn retroarch_core_dirs_for(home: Option<&Path>) -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = Vec::new();
    if IS_WINDOWS {
        if let Some(appdata) = std::env::var_os("APPDATA") {
            dirs.push(PathBuf::from(appdata).join("RetroArch").join("cores"));
        }
        if let Some(program_files) = std::env::var_os("PROGRAMFILES") {
            dirs.push(PathBuf::from(program_files).join("RetroArch").join("cores"));
        }
        return dirs;
    }
    if IS_MACOS {
        if let Some(home) = home {
            dirs.push(
                home.join("Library")
                    .join("Application Support")
                    .join("RetroArch")
                    .join("cores"),
            );
        }
        dirs.push(PathBuf::from(
            "/Applications/RetroArch.app/Contents/Resources/cores",
        ));
        return dirs;
    }
    for base in [
        "/usr/lib/libretro",
        "/usr/lib64/libretro",
        "/usr/local/lib/libretro",
        "/usr/local/lib64/libretro",
    ] {
        dirs.push(PathBuf::from(base));
    }
    if let Some(home) = home {
        dirs.push(home.join(".config").join("retroarch").join("cores"));
        dirs.push(
            home.join(".var")
                .join("app")
                .join(RETROARCH_FLATPAK_APP_ID)
                .join("config")
                .join("retroarch")
                .join("cores"),
        );
    }
    dirs
}

/// The core file this adapter loads when it declares one, else `None`.
///
/// A definition's `core_path` names the location for the platform that
/// generated it. When that exact file is absent the same core name is looked
/// for in the platform's RetroArch core directories, so one Linux literal in a
/// definition no longer hides a core that is installed elsewhere.
pub fn retroarch_core_file(adapter: &Adapter) -> Option<PathBuf> {
    retroarch_core_file_in(adapter, home_dir().as_deref())
}

/// `retroarch_core_file` with the home directory passed in, so a test can
/// point the per-user core folders at a scratch tree.
pub fn retroarch_core_file_in(adapter: &Adapter, home: Option<&Path>) -> Option<PathBuf> {
    let declared = adapter
        .core_path
        .as_deref()
        .map(str::trim)
        .filter(|p| !p.is_empty());
    if let Some(path) = declared
        && Path::new(path).is_file()
    {
        return Some(PathBuf::from(path));
    }
    let name = match declared {
        Some(path) => Path::new(path)
            .file_name()
            .map(|n| n.to_string_lossy().into_owned()),
        None => {
            let choice = core_choice(Some(adapter.retroarch_core.as_str()));
            if choice.is_empty() {
                None
            } else {
                Some(libretro_core_filename(&choice))
            }
        }
    };
    if let Some(name) = name {
        for folder in retroarch_core_dirs_for(home) {
            let candidate = folder.join(&name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    declared.map(PathBuf::from)
}

pub fn flatpak_core_path(core: &str, prefix: &[String]) -> String {
    let sys_dir = libretro_system_core_dir();
    if prefix.first().map(String::as_str) == Some("flatpak")
        && core.starts_with(&sys_dir)
        && let Some(name) = Path::new(core).file_name()
    {
        return retroarch_flatpak_core_dir(None)
            .join(name)
            .to_string_lossy()
            .into_owned();
    }
    core.to_owned()
}

pub fn apply_core_override(adapter: &Adapter, game: &Value) -> Adapter {
    let choice = game
        .get(RETROARCH_CORE_CHOICE_KEY)
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if !valid_core_name(choice) {
        return adapter.clone();
    }
    let mut out = adapter.clone();
    if out.startup_args.iter().any(|a| a == RETROARCH_CORE_TOKEN) {
        out.retroarch_core = choice.to_owned();
        if let Some(core_path) = out.core_path.as_deref() {
            let parent = Path::new(core_path)
                .parent()
                .map(Path::to_path_buf)
                .unwrap_or_default();
            out.core_path = Some(
                parent
                    .join(libretro_core_filename(choice))
                    .to_string_lossy()
                    .into_owned(),
            );
        }
        return out;
    }
    let sys_dir = libretro_system_core_dir();
    let mut replaced = false;
    for idx in 0..out.startup_args.len().saturating_sub(1) {
        if out.startup_args[idx] != "-L" {
            continue;
        }
        let cur = out.startup_args[idx + 1].clone();
        if cur.starts_with(&sys_dir) {
            out.startup_args[idx + 1] = format!("{sys_dir}{}", libretro_core_filename(choice));
            replaced = true;
        } else if cur.ends_with(".dll") && cur.contains("\\cores\\") {
            let dir = cur.rsplit_once('\\').map(|(d, _)| d).unwrap_or("");
            let stem = Path::new(choice)
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or(choice);
            out.startup_args[idx + 1] = format!("{dir}\\{stem}.dll");
            replaced = true;
        }
    }
    if replaced && let Some(core_path) = out.core_path.as_deref() {
        let parent = Path::new(core_path)
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_default();
        out.core_path = Some(
            parent
                .join(libretro_core_filename(choice))
                .to_string_lossy()
                .into_owned(),
        );
    }
    out
}

pub fn installed_retroarch_cores(home: Option<&Path>) -> Vec<Value> {
    let mut found: BTreeMap<String, &'static str> = BTreeMap::new();
    let folders = [
        ("system", PathBuf::from(libretro_system_core_dir())),
        ("flatpak", retroarch_flatpak_core_dir(home)),
    ];
    for (loc, folder) in folders {
        let Ok(rd) = fs::read_dir(&folder) else {
            continue;
        };
        for ent in rd.flatten() {
            let name = ent.file_name().to_string_lossy().into_owned();
            if valid_core_name(&name) {
                found.entry(name).or_insert(loc);
            }
        }
    }
    found
        .into_iter()
        .map(|(name, location)| json!({"name": name, "location": location}))
        .collect()
}

fn is_mame_rom_argument(adapter: &Adapter, args: &[String]) -> bool {
    if args.len() < 2 {
        return false;
    }
    let identity =
        format!("{} {} {}", adapter.adapter_id, adapter.emulator_id, args[0]).to_ascii_lowercase();
    if !identity.contains("mame") {
        return false;
    }
    matches!(
        Path::new(args.last().map(String::as_str).unwrap_or(""))
            .extension()
            .and_then(|e| e.to_str())
            .map(str::to_ascii_lowercase)
            .as_deref(),
        Some("zip" | "7z")
    )
}

pub fn build_adapter_argv(
    adapter: &Adapter,
    game: &Value,
    rom_path: &str,
    prefix_override: Option<Vec<String>>,
    data_dir: &str,
) -> Result<Vec<String>, String> {
    let adapter = apply_core_override(adapter, game);
    let prefix = prefix_override.unwrap_or_else(|| detect_adapter_prefix(&adapter));
    if prefix.is_empty() {
        return Err(format!("No emulator found for {}.", adapter.label));
    }
    let mut args = prefix.clone();
    let emu_dir = path_parent(&prefix[0]);
    let startup = resolved_startup_args(&adapter);
    for (idx, val) in startup.iter().enumerate() {
        let mut text = apply_tokens(val, game, Some(rom_path), data_dir, &emu_dir);
        if idx > 0 && startup[idx - 1] == "-L" {
            text = flatpak_core_path(&text, &prefix);
        }
        args.push(text);
    }
    if is_mame_rom_argument(&adapter, &args)
        && let Some(last) = args.pop()
    {
        let rom = Path::new(&last);
        args.push("-rompath".to_owned());
        args.push(
            rom.parent()
                .map(|p| p.to_string_lossy().into_owned())
                .unwrap_or_default(),
        );
        args.push(
            rom.file_stem()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or(last),
        );
    }
    Ok(args)
}

const TARGET_TOKENS: &[&str] = &[
    "{path}",
    "{imagepath}",
    "{app_id}",
    "{lutris_id}",
    "{heroic_app_id}",
];

fn command_includes_target(command: &str) -> bool {
    let folded = command.to_ascii_lowercase();
    TARGET_TOKENS.iter().any(|tok| folded.contains(tok))
}

#[derive(Debug, Clone)]
pub struct LaunchPlan {
    pub args: Vec<String>,
    pub cwd: String,
    pub precedence: &'static str,
    pub warnings: Vec<String>,
    /// Actual adapter that won command precedence (with per-game core override applied),
    /// or `None` when a custom game command, platform profile, or direct executable won.
    pub adapter: Option<Adapter>,
    /// Effective libretro core path or filename resolved for this launch (empty for non-RetroArch).
    pub effective_core: String,
}

/// Resolve the effective libretro core path/name for an adapter and launch prefix.
pub fn effective_core_for_adapter(adapter: &Adapter, prefix: &[String]) -> String {
    let explicit = adapter.core_path.as_deref().unwrap_or("").trim();
    if !explicit.is_empty() {
        return flatpak_core_path(explicit, prefix);
    }
    let startup = resolved_startup_args(adapter);
    let emu_dir = prefix.first().map(|p| path_parent(p)).unwrap_or_default();
    if let Some(pos) = startup.iter().position(|s| s == "-L")
        && let Some(next) = startup.get(pos + 1)
    {
        let cand = next.replace("{EmulatorDir}", &emu_dir);
        if !cand.trim().is_empty() {
            return flatpak_core_path(&cand, prefix);
        }
    }
    adapter.retroarch_core.trim().to_owned()
}

/// Apply per-platform emulator overrides (`settings.emulator_platform_settings`) and
/// per-game `launch_profile` selection consistently with `pkg/state/launch.py`.
pub fn effective_launch_inputs(
    game: &Value,
    profiles: &Map<String, Value>,
    settings: &Map<String, Value>,
) -> (Value, Map<String, Value>, Vec<String>) {
    let mut eff_game = game.clone();
    let mut eff_profiles = profiles.clone();
    let mut extra_platform_args = Vec::new();
    let platform = game
        .get("platform")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();

    if let Some(platform_override) = settings
        .get("emulator_platform_settings")
        .and_then(Value::as_object)
        .and_then(|m| m.get(&platform))
        .and_then(Value::as_object)
    {
        if let Some(obj) = eff_game.as_object_mut() {
            let has_explicit_adapter = obj
                .get("emulator_adapter_id")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.trim().is_empty())
                || obj
                    .get("emulator_id")
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.trim().is_empty());
            if !has_explicit_adapter
                && let Some(aid) = platform_override
                    .get("adapter_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
            {
                obj.insert("emulator_adapter_id".into(), Value::String(aid.to_owned()));
            }
            let has_explicit_core = obj
                .get(RETROARCH_CORE_CHOICE_KEY)
                .and_then(Value::as_str)
                .is_some_and(|s| !s.trim().is_empty());
            if !has_explicit_core
                && let Some(core) = platform_override
                    .get(RETROARCH_CORE_CHOICE_KEY)
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
            {
                obj.insert(
                    RETROARCH_CORE_CHOICE_KEY.into(),
                    Value::String(core.to_owned()),
                );
            }
        }
        if let Some(extra) = platform_override
            .get("extra_args")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            extra_platform_args = split_command(extra)
                .unwrap_or_else(|_| extra.split_whitespace().map(str::to_owned).collect());
        }
    }

    if let Some(selected_profile) = eff_game
        .get("launch_profile")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && let Some(prof_val) = profiles.get(selected_profile)
    {
        eff_profiles = Map::new();
        eff_profiles.insert(platform, prof_val.clone());
    }

    (eff_game, eff_profiles, extra_platform_args)
}

pub fn resolve_launch(
    game: &Value,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_dir: &Path,
    state: Option<&Value>,
) -> Result<LaunchPlan, String> {
    let path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if path.is_empty() {
        let name = game
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("This game");
        return Err(format!("{name} has no launch path."));
    }
    if !Path::new(&path).exists() {
        return Err(format!("The configured path no longer exists:\n{path}"));
    }
    let data_dir_str = data_dir.to_string_lossy().into_owned();
    let game_command = game
        .get("launch")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
    let mut precedence = "direct_exe";
    let mut args: Option<Vec<String>> = None;
    let mut resolved_adapter: Option<Adapter> = None;
    let mut effective_core = String::new();

    if !game_command.is_empty() {
        let mut a = build_launch_args(game_command, game, Some(&path), &data_dir_str, "");
        if !command_includes_target(game_command) {
            a.push(path.clone());
        }
        args = Some(a);
        precedence = "game_launch";
    } else {
        let aid = game
            .get("emulator_adapter_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let eid = game
            .get("emulator_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        if let Some(adapter) = find_adapter(adapters, aid, eid) {
            let effective = apply_core_override(adapter, game);
            let prefix = detect_adapter_prefix(&effective);
            if !prefix.is_empty()
                && let Ok(a) =
                    build_adapter_argv(&effective, game, &path, Some(prefix.clone()), &data_dir_str)
            {
                effective_core = effective_core_for_adapter(&effective, &prefix);
                resolved_adapter = Some(effective);
                args = Some(a);
                precedence = "game_adapter";
            }
        }
        if args.is_none()
            && let Some(prof_cmd) = profiles
                .get(platform)
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
        {
            let mut a = build_launch_args(prof_cmd, game, Some(&path), &data_dir_str, "");
            if !command_includes_target(prof_cmd) {
                a.push(path.clone());
            }
            args = Some(a);
            precedence = "platform_profile";
        }
        if args.is_none()
            && let Some(detected) = detect_adapter_for_platform(adapters, platform)
        {
            let effective = apply_core_override(detected, game);
            let prefix = detect_adapter_prefix(&effective);
            if !prefix.is_empty()
                && let Ok(a) =
                    build_adapter_argv(&effective, game, &path, Some(prefix.clone()), &data_dir_str)
            {
                effective_core = effective_core_for_adapter(&effective, &prefix);
                resolved_adapter = Some(effective);
                args = Some(a);
                precedence = "registry_adapter";
            }
        }
    }

    let mut final_args = match args {
        Some(a) => a,
        None => {
            precedence = "direct_exe";
            if Path::new(&path)
                .extension()
                .and_then(|e| e.to_str())
                .map(str::to_ascii_lowercase)
                .as_deref()
                == Some("sh")
            {
                let shell = if which("bash").is_some() {
                    "bash"
                } else if which("sh").is_some() {
                    "sh"
                } else if IS_WINDOWS {
                    return Err("Shell scripts require bash or sh on PATH.".to_owned());
                } else {
                    "bash"
                };
                vec![shell.to_owned(), path.clone()]
            } else {
                vec![path.clone()]
            }
        }
    };

    let mut warnings = Vec::new();
    if let Some(st) = state {
        let canonical = launch_emulator_id(game, &final_args);
        if !canonical.is_empty() && is_managed(st, &canonical) {
            let (new_args, meta_warnings) =
                apply_to_command(&canonical, platform, &final_args, st, data_dir);
            final_args = new_args;
            warnings.extend(meta_warnings);
        }
    }

    let cwd = Path::new(&path)
        .parent()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default();
    Ok(LaunchPlan {
        args: final_args,
        cwd,
        precedence,
        warnings,
        adapter: resolved_adapter,
        effective_core,
    })
}

fn launch_emulator_id(game: &Value, args: &[String]) -> String {
    for key in ["emulator_id", "emulator_adapter_id"] {
        if let Some(val) = game.get(key).and_then(Value::as_str)
            && let Ok(c) = canonical_emulator_id(val)
        {
            return c.to_owned();
        }
    }
    // `flatpak run org.libretro.RetroArch ...` runs an emulator too: identify it from the
    // Flatpak app ID, otherwise managed emulator settings are silently skipped.
    if let Some(app_id) = crate::settings::flatpak_app_id_from_argv(args)
        && let Ok(c) = canonical_emulator_id(app_id)
    {
        return c.to_owned();
    }
    let exe = Path::new(args.first().map(String::as_str).unwrap_or(""))
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if exe.starts_with("mame") {
        return "mame".to_owned();
    }
    if exe.contains("retroarch") {
        return "retroarch".to_owned();
    }
    String::new()
}

pub fn scan_folder(
    folder: &Path,
    adapters: &[Adapter],
    emulator_id: Option<&str>,
    recursive: bool,
) -> Result<Vec<Value>, String> {
    let dir = expand_user(folder);
    if !dir.is_dir() {
        return Err("Scan folder does not exist.".to_owned());
    }
    let eid = emulator_id.unwrap_or("").trim();
    let explicit_emulator = !eid.is_empty();
    let filtered: Vec<&Adapter> = if !explicit_emulator {
        sort_adapters_by_priority(adapters)
    } else {
        adapters
            .iter()
            .filter(|a| a.emulator_id == eid || a.adapter_id == eid)
            .collect()
    };
    let mut ext_map: HashMap<String, &Adapter> = HashMap::new();
    for a in &filtered {
        for ext in &a.extensions {
            ext_map.entry(ext.clone()).or_insert(*a);
        }
    }
    let mut by_platform: HashMap<&str, &Adapter> = HashMap::new();
    for a in &filtered {
        by_platform.entry(a.platform.as_str()).or_insert(*a);
    }
    let declared: HashSet<String> = ext_map.keys().cloned().collect();
    let mut games = Vec::new();
    collect_folder_games(
        &dir,
        recursive,
        explicit_emulator,
        &ext_map,
        &by_platform,
        &declared,
        &mut games,
        0,
    );
    Ok(games)
}

const MAX_FOLDER_SCAN_DEPTH: usize = 16;

#[allow(clippy::too_many_arguments)]
fn collect_folder_games(
    dir: &Path,
    recursive: bool,
    explicit_emulator: bool,
    ext_map: &HashMap<String, &Adapter>,
    by_platform: &HashMap<&str, &Adapter>,
    declared: &HashSet<String>,
    out: &mut Vec<Value>,
    depth: usize,
) {
    if depth > MAX_FOLDER_SCAN_DEPTH {
        return;
    }
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    for ent in rd.flatten() {
        let Ok(ft) = ent.file_type() else {
            continue;
        };
        // Never recurse into symlinked directories (RH-55 stack-overflow DoS).
        if ft.is_symlink() {
            continue;
        }
        let path = ent.path();
        if ft.is_dir() {
            if recursive {
                collect_folder_games(
                    &path,
                    true,
                    explicit_emulator,
                    ext_map,
                    by_platform,
                    declared,
                    out,
                    depth + 1,
                );
            }
            continue;
        }
        if !ft.is_file() {
            continue;
        }
        let Some(rom_name) = path.file_name().map(|s| s.to_string_lossy().into_owned()) else {
            continue;
        };
        let Some(ext) = match_extension(&rom_name, declared) else {
            continue;
        };
        let Some(default_adapter) = ext_map.get(&ext) else {
            continue;
        };
        let mut adapter = *default_adapter;
        let mut platform = adapter.platform.clone();
        if !explicit_emulator
            && rom_detect::is_cascade_extension(&ext)
            && let Some(detected) = rom_detect::detect_disc_platform(&path)
        {
            platform = detected.platform;
            if let Some(matched) = by_platform.get(platform.as_str()) {
                adapter = *matched;
            }
        }
        let name = stem_for_extension(&rom_name, Some(&ext));
        out.push(json!({
            "name": name,
            "platform": platform,
            "path": path.to_string_lossy(),
            "rom_name": rom_name,
            "source": adapter.label,
            "emulator_def": adapter.adapter_id,
            "emulator_id": adapter.emulator_id,
        }));
    }
}

pub fn merge_profiles_from_definitions(
    existing: &Map<String, Value>,
    adapters: &[Adapter],
) -> Map<String, Value> {
    let mut out = existing.clone();
    for a in adapters {
        let prefix = detect_adapter_prefix(a);
        if prefix.is_empty() {
            continue;
        }
        if let Ok(cmd) =
            build_adapter_argv(a, &json!({"name": a.label}), "{path}", Some(prefix), "")
        {
            out.entry(a.platform.clone())
                .or_insert_with(|| Value::String(join_command(&cmd)));
        }
    }
    out
}

pub fn list_scan_configs(state: &Value) -> Vec<Value> {
    state
        .get("settings")
        .and_then(|s| s.get("emulator_scan_configs"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
}

pub fn save_scan_config(
    state: &mut Value,
    folder: &str,
    emulator_id: &str,
    auto_update: bool,
) -> Result<Value, String> {
    let f = folder.trim();
    let e = emulator_id.trim();
    if f.is_empty() || e.is_empty() {
        return Err("Folder and emulator id are required.".to_owned());
    }
    let mut configs = list_scan_configs(state);
    configs.retain(|item| item.get("folder").and_then(Value::as_str) != Some(f));
    let entry = json!({
        "folder": f,
        "emulator_id": e,
        "auto_update": auto_update,
    });
    configs.push(entry.clone());
    if let Some(root) = state.as_object_mut() {
        let settings = root
            .entry("settings")
            .or_insert_with(|| Value::Object(Map::new()));
        if let Some(s) = settings.as_object_mut() {
            s.insert("emulator_scan_configs".into(), Value::Array(configs));
        }
    }
    Ok(entry)
}

pub fn platform_options_for_extension(extension: &str, adapters: &[Adapter]) -> Vec<String> {
    let clean = extension.trim().to_ascii_lowercase();
    let bare = clean.trim_start_matches('.');
    let dotted = format!(".{bare}");
    if !AMBIGUOUS_DISC_EXTENSIONS.contains(&dotted.as_str()) {
        return Vec::new();
    }
    let mut plats: Vec<String> = adapters
        .iter()
        .filter(|a| a.extensions.iter().any(|e| e == bare) && !a.platform.is_empty())
        .map(|a| a.platform.clone())
        .collect();
    plats.sort();
    plats.dedup();
    if plats.len() > 1 { plats } else { Vec::new() }
}

/// Layered disc/ROM platform detection shared by `scan_folder` and `openbox-imports::rom_detect`.
///
/// Mirrors `pkg/parity/parity_rom_detect.py` tables and cascade rules (issue #101):
/// Header sniffing -> closest-parent folder name -> filename tag / PSP title ID.
pub mod rom_detect {
    use std::fs::File;
    use std::io::{self, Cursor, Read, Seek, SeekFrom};
    use std::path::{Path, PathBuf};
    use std::sync::LazyLock;

    use flate2::read::DeflateDecoder;
    use regex::Regex;

    pub const PSP: &str = "PSP";
    pub const PS1: &str = "PlayStation";
    pub const PS2: &str = "PlayStation 2";
    pub const PS3: &str = "PlayStation 3";
    pub const PS_VITA: &str = "PlayStation Vita";
    pub const GAMECUBE: &str = "GameCube";
    pub const WII: &str = "Wii";
    pub const WIIWARE: &str = "WiiWare";
    pub const WII_U: &str = "Wii U";
    pub const XBOX: &str = "Xbox";
    pub const XBOX_360: &str = "Xbox 360";
    pub const DREAMCAST: &str = "Sega Dreamcast";
    pub const SATURN: &str = "Sega Saturn";
    pub const SEGA_CD: &str = "Sega CD";
    pub const GENESIS: &str = "Sega Genesis";
    pub const PC_ENGINE: &str = "PC Engine";
    pub const THREE_DO: &str = "3DO";
    pub const ATARI_2600: &str = "Atari 2600";
    pub const ATARI_7800: &str = "Atari 7800";
    pub const ARCADE: &str = "Arcade";

    /// Extensions the layered cascade may decide (undotted, lowercase).
    pub const CASCADE_EXTENSIONS: &[&str] = &[
        "iso", "bin", "img", "cue", "chd", "ciso", "cso", "pbp", "wad", "m3u",
    ];

    /// Console ROM extensions recognized inside archives (dotted, lowercase).
    /// Empty platform means ambiguous disc: platform comes from the cascade.
    pub const CONSOLE_ROM_PLATFORMS: &[(&str, &str)] = &[
        (".nes", "NES"),
        (".sfc", "SNES"),
        (".smc", "SNES"),
        (".gba", "Game Boy Advance"),
        (".gb", "Game Boy"),
        (".gbc", "Game Boy Color"),
        (".n64", "Nintendo 64"),
        (".z64", "Nintendo 64"),
        (".v64", "Nintendo 64"),
        (".nds", "Nintendo DS"),
        (".3ds", "Nintendo 3DS"),
        (".3dsx", "Nintendo 3DS"),
        (".cia", "Nintendo 3DS"),
        (".cci", "Nintendo 3DS"),
        (".cxi", "Nintendo 3DS"),
        (".md", GENESIS),
        (".gen", GENESIS),
        (".smd", GENESIS),
        (".sms", "Sega Master System"),
        (".sg", "Sega Master System"),
        (".gg", "Sega Game Gear"),
        (".pce", PC_ENGINE),
        (".sgx", PC_ENGINE),
        (".a26", ATARI_2600),
        (".a78", ATARI_7800),
        (".j64", "Atari Jaguar"),
        (".jag", "Atari Jaguar"),
        (".lnx", "Atari Lynx"),
        (".ngp", "Neo Geo Pocket"),
        (".ngc", "Neo Geo Pocket"),
        (".vb", "Virtual Boy"),
        (".vboy", "Virtual Boy"),
        (".ws", "WonderSwan"),
        (".wsc", "WonderSwan"),
        (".d64", "Commodore 64"),
        (".g64", "Commodore 64"),
        (".t64", "Commodore 64"),
        (".adf", "Amiga"),
        (".ipf", "Amiga"),
        (".mx1", "MSX"),
        (".mx2", "MSX"),
        (".rom", "MSX"),
        (".gcm", GAMECUBE),
        (".gcz", GAMECUBE),
        (".rvz", GAMECUBE),
        (".wbfs", WII),
        (".wia", WII),
        (".wua", WII_U),
        (".wud", WII_U),
        (".wux", WII_U),
        (".nsp", "Nintendo Switch"),
        (".xci", "Nintendo Switch"),
        (".vpk", PS_VITA),
        (".p8", "PICO-8"),
        (".p8.png", "PICO-8"),
        (".gdi", DREAMCAST),
        (".cdi", DREAMCAST),
        (".xiso", XBOX),
        (".xex", XBOX_360),
        (".iso", ""),
        (".bin", ""),
        (".img", ""),
        (".cue", ""),
        (".chd", ""),
        (".ciso", ""),
        (".cso", ""),
        (".pbp", ""),
        (".wad", ""),
        (".m3u", ""),
    ];

    const MAX_SNIFF_READ: usize = 64 * 1024;
    const MAX_SYSTEM_CNF: usize = 4 * 1024;
    const PS2_SIZE_THRESHOLD: u64 = 800 * 1024 * 1024;
    const MAX_FOLDER_LEVELS: usize = 4;
    const MAX_SHEET_DEPTH: usize = 3;

    #[derive(Debug, Clone, PartialEq, Eq)]
    pub struct DiscDetection {
        pub platform: String,
        pub reason: String,
    }

    impl DiscDetection {
        fn new(platform: &str, reason: impl Into<String>) -> Self {
            Self {
                platform: platform.to_owned(),
                reason: reason.into(),
            }
        }
    }

    pub fn is_cascade_extension(ext: &str) -> bool {
        let bare = ext.trim().trim_start_matches('.').to_ascii_lowercase();
        CASCADE_EXTENSIONS.contains(&bare.as_str())
    }

    /// The longest known ROM/archive suffix of `name` (`.p8.png` beats `.png`), else its last suffix (undotted).
    pub fn longest_or_last_extension(name: &str) -> String {
        let base = name
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or(name)
            .to_ascii_lowercase();
        for (idx, ch) in base.char_indices() {
            if ch != '.' {
                continue;
            }
            let suffix = &base[idx..];
            if matches!(suffix, ".zip" | ".7z" | ".rar")
                || CONSOLE_ROM_PLATFORMS.iter().any(|(k, _)| *k == suffix)
            {
                return suffix.trim_start_matches('.').to_owned();
            }
        }
        Path::new(&base)
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_owned()
    }

    pub fn console_rom_platform(ext: &str) -> Option<&'static str> {
        let dotted = format!(".{}", ext.trim_start_matches('.').to_ascii_lowercase());
        CONSOLE_ROM_PLATFORMS
            .iter()
            .find(|(k, _)| *k == dotted)
            .map(|(_, v)| *v)
    }

    /// Can `platform` plausibly own a file with extension `ext`?
    /// Matches Python `COMPATIBLE_PLATFORMS` exactly.
    pub fn platform_fits_extension(platform: &str, ext: &str) -> bool {
        let bare = ext.trim_start_matches('.').to_ascii_lowercase();
        let disc = [
            PSP, PS1, PS2, PS3, GAMECUBE, WII, XBOX, XBOX_360, DREAMCAST, SATURN, SEGA_CD,
            THREE_DO, PC_ENGINE,
        ];
        match bare.as_str() {
            "iso" => [
                PSP, PS1, PS2, PS3, GAMECUBE, WII, XBOX, XBOX_360, DREAMCAST, SATURN, SEGA_CD,
                THREE_DO,
            ]
            .contains(&platform),
            "bin" => [
                PS1, PS2, SATURN, SEGA_CD, DREAMCAST, GENESIS, ATARI_2600, ATARI_7800, THREE_DO,
            ]
            .contains(&platform),
            "img" => [PS1, PS2, SATURN, SEGA_CD, DREAMCAST].contains(&platform),
            "cue" => {
                [PS1, PS2, SATURN, SEGA_CD, DREAMCAST, PC_ENGINE, THREE_DO].contains(&platform)
            }
            "chd" => [
                PS1, PS2, PSP, SATURN, SEGA_CD, DREAMCAST, PC_ENGINE, THREE_DO,
            ]
            .contains(&platform),
            "ciso" => [GAMECUBE, WII, PS2, PSP].contains(&platform),
            "cso" => [PSP, PS2].contains(&platform),
            "pbp" => [PSP, PS1].contains(&platform),
            "wad" => [WII, WIIWARE].contains(&platform),
            "m3u" => disc.contains(&platform),
            _ => false,
        }
    }

    fn slug_platform(slug: &str) -> Option<&'static str> {
        Some(match slug {
            "arcade" | "mame" | "fbneo" | "fba" | "finalburn" | "finalburnneo" | "neogeo"
            | "cps" | "cps1" | "cps2" | "cps3" => ARCADE,
            "psp" | "playstationportable" | "pspminis" | "sonyplaystationportable" | "sonypsp" => {
                PSP
            }
            "psx" | "ps1" | "psone" | "playstation" | "playstation1" | "sonyplaystation"
            | "sonyplaystation1" | "sonypsx" => PS1,
            "ps2" | "playstation2" | "sonyplaystation2" | "sonyps2" => PS2,
            "ps3" | "playstation3" | "sonyplaystation3" => PS3,
            "psvita" | "vita" | "playstationvita" | "sonyplaystationvita" => PS_VITA,
            "gc" | "gamecube" | "ngc" | "nintendogamecube" => GAMECUBE,
            "wii" | "nintendowii" => WII,
            "wiiware" | "nintendowiiware" => WIIWARE,
            "wiiu" | "nintendowiiu" => WII_U,
            "dreamcast" | "dc" | "segadreamcast" => DREAMCAST,
            "saturn" | "segasaturn" => SATURN,
            "segacd" | "megacd" | "segamegacd" => SEGA_CD,
            "genesis" | "megadrive" | "md" | "segagenesis" | "segamegadrive" => GENESIS,
            "xbox" | "microsoftxbox" => XBOX,
            "xbox360" | "microsoftxbox360" | "x360" => XBOX_360,
            "gba" | "gameboyadvance" => "Game Boy Advance",
            "gbc" | "gameboycolor" => "Game Boy Color",
            "gb" | "gameboy" => "Game Boy",
            "snes" | "sfc" | "superfamicom" | "supernintendo" => "SNES",
            "nes" | "famicom" => "NES",
            "n64" | "nintendo64" => "Nintendo 64",
            "nds" | "nintendods" => "Nintendo DS",
            "3ds" | "n3ds" | "nintendo3ds" => "Nintendo 3DS",
            "switch" | "nintendoswitch" => "Nintendo Switch",
            "atari2600" => ATARI_2600,
            "atari7800" => ATARI_7800,
            "atarijaguar" | "jaguar" => "Atari Jaguar",
            "atarilynx" | "lynx" => "Atari Lynx",
            "mastersystem" | "sms" | "segamastersystem" => "Sega Master System",
            "gamegear" | "gg" | "segagamegear" => "Sega Game Gear",
            "pcengine" | "pce" | "tg16" | "turbografx16" | "pcenginecd" | "tgcd" => PC_ENGINE,
            "ngp" | "ngpc" | "neogeopocket" => "Neo Geo Pocket",
            "virtualboy" | "vb" => "Virtual Boy",
            "wonderswan" | "wswan" | "wonderswancolor" | "wswanc" => "WonderSwan",
            "c64" | "commodore64" => "Commodore 64",
            "amiga" => "Amiga",
            "msx" | "msx2" => "MSX",
            "pico8" => "PICO-8",
            "3do" => THREE_DO,
            _ => return None,
        })
    }

    /// Match a single folder name to a platform.
    ///
    /// Matches the whole normalized name (lowercase alnum) first, then the longest
    /// contiguous run of tokens split on `[\s\-.,()\[\]{}&+]+`. Underscores are
    /// never split because temporary directories and slugs contain them.
    pub fn folder_name_platform(name: &str) -> Option<&'static str> {
        let lower = name.to_ascii_lowercase();
        let whole: String = lower
            .chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .collect();
        if !whole.is_empty()
            && let Some(platform) = slug_platform(&whole)
        {
            return Some(platform);
        }
        let tokens: Vec<String> = lower
            .split(|c: char| {
                c.is_whitespace()
                    || matches!(
                        c,
                        '-' | '.' | ',' | '(' | ')' | '[' | ']' | '{' | '}' | '&' | '+'
                    )
            })
            .map(|tok| {
                tok.chars()
                    .filter(|c| c.is_ascii_alphanumeric())
                    .collect::<String>()
            })
            .filter(|tok| !tok.is_empty())
            .collect();
        if tokens.is_empty() {
            return None;
        }
        for n in (1..=tokens.len().min(4)).rev() {
            for window in tokens.windows(n) {
                if let Some(platform) = slug_platform(&window.concat()) {
                    return Some(platform);
                }
            }
        }
        None
    }

    /// Closest-first ancestor folder hint for `path` (or `parent` dir), up to 4 levels.
    pub fn folder_hint(path: &Path, ext: &str) -> Option<DiscDetection> {
        let mut current = path.parent();
        for _ in 0..MAX_FOLDER_LEVELS {
            let Some(dir) = current else {
                break;
            };
            if let Some(name) = dir.file_name().and_then(|n| n.to_str())
                && let Some(platform) = folder_name_platform(name)
                && platform_fits_extension(platform, ext)
            {
                return Some(DiscDetection::new(platform, "folder"));
            }
            current = dir.parent();
        }
        None
    }

    /// True when the closest recognized ancestor folder (≤4 levels) is an arcade slug.
    pub fn in_arcade_folder(path: &Path) -> bool {
        let mut current = path.parent();
        for _ in 0..MAX_FOLDER_LEVELS {
            let Some(dir) = current else {
                return false;
            };
            if let Some(name) = dir.file_name().and_then(|n| n.to_str()) {
                match folder_name_platform(name) {
                    Some(ARCADE) => return true,
                    Some(_) => return false,
                    None => {}
                }
            }
            current = dir.parent();
        }
        false
    }

    static TAG_RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i)[\[(]\s*(psp|ps2|ps1|psx|gc|gamecube|wii|dc|dreamcast|saturn|sega\s*cd)\s*[\])]",
        )
        .expect("valid tag regex")
    });
    static PSP_SERIAL_RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i)(?:^|[^a-z0-9])(?:ULUS|ULES|ULJM|ULJS|UCUS|UCES|UCJM|UCJS|ULAS|UCAS|NPUH|NPEH|NPJH|NPUG|NPEG|NPJG|NPUZ|NPEZ|NPJZ)[-_ ]?\d{5}(?:[^0-9]|$)",
        )
        .expect("valid psp serial regex")
    });

    pub fn serial_hint(name: &str) -> Option<DiscDetection> {
        if let Some(caps) = TAG_RE.captures(name) {
            let tag: String = caps[1]
                .to_ascii_lowercase()
                .chars()
                .filter(|c| !c.is_whitespace())
                .collect();
            let platform = match tag.as_str() {
                "psp" => PSP,
                "ps2" => PS2,
                "ps1" | "psx" => PS1,
                "gc" | "gamecube" => GAMECUBE,
                "wii" => WII,
                "dc" | "dreamcast" => DREAMCAST,
                "saturn" => SATURN,
                _ => SEGA_CD,
            };
            return Some(DiscDetection::new(platform, "tag"));
        }
        if PSP_SERIAL_RE.is_match(name) {
            return Some(DiscDetection::new(PSP, "serial"));
        }
        None
    }

    fn read_at<R: Read + Seek>(r: &mut R, offset: u64, len: usize) -> Option<Vec<u8>> {
        r.seek(SeekFrom::Start(offset)).ok()?;
        let mut buf = vec![0u8; len];
        r.read_exact(&mut buf).ok()?;
        Some(buf)
    }

    fn read_up_to<R: Read + Seek>(r: &mut R, offset: u64, len: usize) -> Vec<u8> {
        if r.seek(SeekFrom::Start(offset)).is_err() {
            return Vec::new();
        }
        let mut buf = Vec::with_capacity(len);
        let _ = r.by_ref().take(len as u64).read_to_end(&mut buf);
        buf
    }

    fn be32(b: &[u8], at: usize) -> Option<u32> {
        b.get(at..at + 4)
            .map(|s| u32::from_be_bytes([s[0], s[1], s[2], s[3]]))
    }

    fn le32(b: &[u8], at: usize) -> Option<u32> {
        b.get(at..at + 4)
            .map(|s| u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
    }

    fn le64(b: &[u8], at: usize) -> Option<u64> {
        b.get(at..at + 8).map(|s| {
            let mut a = [0u8; 8];
            a.copy_from_slice(s);
            u64::from_le_bytes(a)
        })
    }

    fn be64(b: &[u8], at: usize) -> Option<u64> {
        b.get(at..at + 8).map(|s| {
            let mut a = [0u8; 8];
            a.copy_from_slice(s);
            u64::from_be_bytes(a)
        })
    }

    fn contains(hay: &[u8], needle: &[u8]) -> bool {
        hay.windows(needle.len()).any(|w| w == needle)
    }

    #[derive(Clone, Copy)]
    struct IsoLayout {
        sector: u64,
        data_offset: u64,
    }

    fn iso_layout<R: Read + Seek>(r: &mut R) -> Option<IsoLayout> {
        for (sector, data_offset) in [(2048u64, 0u64), (2352, 24), (2352, 16)] {
            let pos = 16 * sector + data_offset + 1;
            if read_at(r, pos, 5).as_deref() == Some(b"CD001") {
                return Some(IsoLayout {
                    sector,
                    data_offset,
                });
            }
        }
        None
    }

    fn read_logical<R: Read + Seek>(r: &mut R, layout: IsoLayout, lba: u64, len: usize) -> Vec<u8> {
        let len = len.min(MAX_SNIFF_READ);
        if layout.sector == 2048 {
            return read_up_to(r, lba.saturating_mul(2048), len);
        }
        let mut out = Vec::with_capacity(len);
        let mut n = 0u64;
        while out.len() < len {
            let pos = (lba + n)
                .saturating_mul(layout.sector)
                .saturating_add(layout.data_offset);
            let chunk = read_up_to(r, pos, (len - out.len()).min(2048));
            if chunk.is_empty() {
                break;
            }
            let short = chunk.len() < 2048;
            out.extend_from_slice(&chunk);
            if short {
                break;
            }
            n += 1;
        }
        out
    }

    struct DirEntry {
        name: String,
        extent: u64,
        size: usize,
    }

    fn parse_directory(data: &[u8]) -> Vec<DirEntry> {
        let mut out = Vec::new();
        let mut i = 0usize;
        while i < data.len() {
            let len = data[i] as usize;
            if len == 0 {
                i = (i / 2048 + 1) * 2048;
                continue;
            }
            if len < 34 || i + len > data.len() {
                break;
            }
            let rec = &data[i..i + len];
            let name_len = rec[32] as usize;
            if 33 + name_len <= rec.len() {
                let raw = &rec[33..33 + name_len];
                if raw != [0] && raw != [1] {
                    let mut name = String::from_utf8_lossy(raw).to_ascii_uppercase();
                    if let Some(cut) = name.find(';') {
                        name.truncate(cut);
                    }
                    let name = name.trim_end_matches('.').to_owned();
                    out.push(DirEntry {
                        name,
                        extent: u64::from(le32(rec, 2).unwrap_or(0)),
                        size: le32(rec, 10).unwrap_or(0) as usize,
                    });
                }
            }
            i += len;
        }
        out
    }

    /// Outcome of sniffing one header: decided platform, magic-present-but-undecided
    /// (`.pbp`/`.cso` fall back to PSP after folder/serial hints), or no signal.
    pub enum SniffOutcome {
        Platform(String),
        DefaultPsp,
        Unknown,
    }

    fn sniff_iso9660<R: Read + Seek>(r: &mut R, size: u64) -> Option<String> {
        let layout = iso_layout(r)?;
        let pvd = read_logical(r, layout, 16, 2048);
        if pvd.len() < 190 {
            return None;
        }
        let system_id = String::from_utf8_lossy(&pvd[8..40]).to_ascii_uppercase();
        if system_id.contains("PSP GAME") {
            return Some(PSP.to_owned());
        }
        let root = &pvd[156..190];
        let root_extent = u64::from(le32(root, 2).unwrap_or(0));
        let root_size = le32(root, 10).unwrap_or(0) as usize;
        let entries = if root_extent > 0 && root_size > 0 {
            parse_directory(&read_logical(r, layout, root_extent, root_size))
        } else {
            Vec::new()
        };
        let has = |n: &str| entries.iter().any(|e| e.name == n);
        if has("PSP_GAME") || has("UMD_DATA.BIN") {
            return Some(PSP.to_owned());
        }
        if has("PS3_GAME") || has("PS3_DISC.SFB") {
            return Some(PS3.to_owned());
        }
        if has("DEFAULT.XEX") {
            return Some(XBOX_360.to_owned());
        }
        if has("DEFAULT.XBE") {
            return Some(XBOX.to_owned());
        }
        if let Some(cnf) = entries.iter().find(|e| e.name == "SYSTEM.CNF") {
            let text = read_logical(r, layout, cnf.extent, cnf.size.min(MAX_SYSTEM_CNF));
            let upper = String::from_utf8_lossy(&text).to_ascii_uppercase();
            if upper.contains("BOOT2") {
                return Some(PS2.to_owned());
            }
            if upper.contains("BOOT") {
                return Some(PS1.to_owned());
            }
        }
        if system_id.contains("PLAYSTATION") {
            return Some(if size > PS2_SIZE_THRESHOLD {
                PS2.to_owned()
            } else {
                PS1.to_owned()
            });
        }
        None
    }

    fn sniff_raw_image<R: Read + Seek>(r: &mut R, ext: &str, size: u64) -> SniffOutcome {
        let head = read_up_to(r, 0, 0x200);
        if head.starts_with(b"WBFS") {
            return SniffOutcome::Platform(WII.to_owned());
        }
        if be32(&head, 0x1C) == Some(0xC233_9F3D) {
            return SniffOutcome::Platform(GAMECUBE.to_owned());
        }
        if be32(&head, 0x18) == Some(0x5D1C_9EA3) {
            return SniffOutcome::Platform(WII.to_owned());
        }
        let first = &head[..head.len().min(64)];
        if contains(first, b"SEGA SEGAKATANA") {
            return SniffOutcome::Platform(DREAMCAST.to_owned());
        }
        if contains(first, b"SEGA SEGASATURN") {
            return SniffOutcome::Platform(SATURN.to_owned());
        }
        if contains(first, b"SEGADISCSYSTEM") {
            return SniffOutcome::Platform(SEGA_CD.to_owned());
        }
        let three_do = b"\x01\x5a\x5a\x5a\x5a\x5a\x01";
        if head.starts_with(three_do) || head.get(0x10..0x17) == Some(&three_do[..]) {
            return SniffOutcome::Platform(THREE_DO.to_owned());
        }
        if matches!(ext, "bin" | "img")
            && let Some(sig) = head.get(0x100..0x110)
            && (sig.starts_with(b"SEGA MEGA DRIVE")
                || sig.starts_with(b"SEGA GENESIS")
                || sig.starts_with(b"SEGA 32X"))
        {
            return SniffOutcome::Platform(GENESIS.to_owned());
        }
        for (offset, platform) in [
            (0x1_0000u64, XBOX),
            (0x18_310_000, XBOX),
            (0xFDA_0000, XBOX_360),
            (0x209_0000, XBOX_360),
        ] {
            if offset + 20 <= size
                && read_at(r, offset, 20).as_deref() == Some(b"MICROSOFT*XBOX*MEDIA")
            {
                return SniffOutcome::Platform(platform.to_owned());
            }
        }
        match sniff_iso9660(r, size) {
            Some(p) => SniffOutcome::Platform(p),
            None => SniffOutcome::Unknown,
        }
    }

    struct CsoReader<R> {
        inner: R,
        total: u64,
        block_size: u64,
        align: u32,
        pos: u64,
        cache: Option<(u64, Vec<u8>)>,
    }

    impl<R: Read + Seek> CsoReader<R> {
        fn open(mut inner: R) -> Option<Self> {
            let hdr = read_at(&mut inner, 0, 24)?;
            if &hdr[0..4] != b"CISO" {
                return None;
            }
            let header_size = le32(&hdr, 4)?;
            if header_size != 0 && header_size != 0x18 {
                return None;
            }
            let total = le64(&hdr, 8)?;
            let block_size = u64::from(le32(&hdr, 16)?);
            let align = u32::from(hdr[21]);
            if !(2048..=1 << 20).contains(&block_size)
                || !block_size.is_power_of_two()
                || total == 0
                || total > 64 * 1024 * 1024 * 1024
                || align > 16
            {
                return None;
            }
            Some(Self {
                inner,
                total,
                block_size,
                align,
                pos: 0,
                cache: None,
            })
        }

        fn block(&mut self, index: u64) -> io::Result<&[u8]> {
            if self.cache.as_ref().is_none_or(|(i, _)| *i != index) {
                let bad = || io::Error::new(io::ErrorKind::InvalidData, "bad CSO block");
                let idx = read_at(&mut self.inner, 24 + index * 4, 8).ok_or_else(bad)?;
                let i0 = le32(&idx, 0).ok_or_else(bad)?;
                let i1 = le32(&idx, 4).ok_or_else(bad)?;
                let plain = i0 & 0x8000_0000 != 0;
                let start = u64::from(i0 & 0x7FFF_FFFF) << self.align;
                let end = u64::from(i1 & 0x7FFF_FFFF) << self.align;
                if end < start || end - start > self.block_size * 2 + 64 {
                    return Err(bad());
                }
                let raw =
                    read_at(&mut self.inner, start, (end - start) as usize).ok_or_else(bad)?;
                let mut data = Vec::with_capacity(self.block_size as usize);
                if plain {
                    data.extend_from_slice(&raw[..raw.len().min(self.block_size as usize)]);
                } else {
                    DeflateDecoder::new(&raw[..])
                        .take(self.block_size)
                        .read_to_end(&mut data)?;
                }
                self.cache = Some((index, data));
            }
            Ok(self
                .cache
                .as_ref()
                .map(|(_, d)| d.as_slice())
                .unwrap_or(&[]))
        }
    }

    impl<R: Read + Seek> Read for CsoReader<R> {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            if self.pos >= self.total || buf.is_empty() {
                return Ok(0);
            }
            let bs = self.block_size;
            let index = self.pos / bs;
            let within = (self.pos % bs) as usize;
            let remaining_total = self.total - self.pos;
            let block = self.block(index)?;
            if within >= block.len() {
                return Ok(0);
            }
            let n = (block.len() - within)
                .min(buf.len())
                .min(remaining_total.min(usize::MAX as u64) as usize);
            buf[..n].copy_from_slice(&block[within..within + n]);
            self.pos += n as u64;
            Ok(n)
        }
    }

    impl<R: Read + Seek> Seek for CsoReader<R> {
        fn seek(&mut self, to: SeekFrom) -> io::Result<u64> {
            let next = match to {
                SeekFrom::Start(p) => Some(p),
                SeekFrom::End(d) => self.total.checked_add_signed(d),
                SeekFrom::Current(d) => self.pos.checked_add_signed(d),
            };
            self.pos =
                next.ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "bad seek"))?;
            Ok(self.pos)
        }
    }

    fn sniff_ciso<R: Read + Seek>(r: &mut R, ext: &str) -> SniffOutcome {
        let Some(hdr) = read_at(r, 0, 8) else {
            return SniffOutcome::Unknown;
        };
        if &hdr[0..4] != b"CISO" {
            return SniffOutcome::Unknown;
        }
        let field = le32(&hdr, 4).unwrap_or(0);
        if field != 0 && field != 0x18 {
            // Dolphin CISO: block size >= 0x8000, disc header at 0x8000.
            if field >= 0x8000
                && let Some(disc) = read_at(r, 0x8000, 0x20)
            {
                if be32(&disc, 0x1C) == Some(0xC233_9F3D) {
                    return SniffOutcome::Platform(GAMECUBE.to_owned());
                }
                if be32(&disc, 0x18) == Some(0x5D1C_9EA3) {
                    return SniffOutcome::Platform(WII.to_owned());
                }
            }
            return SniffOutcome::Unknown;
        }
        if let Some(mut cso) = CsoReader::open(r) {
            let total = cso.total;
            if let Some(found) = sniff_iso9660(&mut cso, total) {
                return SniffOutcome::Platform(found);
            }
        }
        if ext == "cso" {
            SniffOutcome::DefaultPsp
        } else {
            SniffOutcome::Unknown
        }
    }

    pub fn parse_sfo_strings(data: &[u8]) -> Vec<(String, String)> {
        let mut out = Vec::new();
        if data.len() < 20 || &data[0..4] != b"\x00PSF" {
            return out;
        }
        let key_table = le32(data, 8).unwrap_or(0) as usize;
        let data_table = le32(data, 12).unwrap_or(0) as usize;
        let count = (le32(data, 16).unwrap_or(0) as usize).min(256);
        for i in 0..count {
            let off = 20 + i * 16;
            let Some(entry) = data.get(off..off + 16) else {
                break;
            };
            let key_offset = u16::from_le_bytes([entry[0], entry[1]]) as usize;
            let fmt = u16::from_le_bytes([entry[2], entry[3]]);
            let len = le32(entry, 4).unwrap_or(0) as usize;
            let value_offset = le32(entry, 12).unwrap_or(0) as usize;
            if !matches!(fmt, 0x0204 | 0x0004) {
                continue;
            }
            let kstart = key_table.saturating_add(key_offset);
            let Some(kslice) = data.get(kstart..) else {
                continue;
            };
            let kend = kslice.iter().position(|&b| b == 0).unwrap_or(kslice.len());
            let key = String::from_utf8_lossy(&kslice[..kend]).into_owned();
            let vstart = data_table.saturating_add(value_offset);
            let vend = vstart.saturating_add(len).min(data.len());
            if vstart >= vend {
                continue;
            }
            let raw = &data[vstart..vend];
            let vlen = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
            out.push((key, String::from_utf8_lossy(&raw[..vlen]).trim().to_owned()));
        }
        out
    }

    const PS1_SERIAL_PREFIXES: &[&str] = &[
        "SLUS", "SCUS", "SLES", "SCES", "SLPS", "SCPS", "SLPM", "SCED", "SIPS", "PAPX", "PCPX",
    ];

    fn is_psp_disc_id(id: &str) -> bool {
        let up = id.to_ascii_uppercase();
        let b = up.as_bytes();
        if b.len() < 4 || !b[2].is_ascii_alphabetic() || !b[3].is_ascii_alphabetic() {
            return false;
        }
        match &up[..2] {
            "UL" | "UC" => true,
            "NP" => matches!(b[3], b'H' | b'G' | b'Z' | b'X'),
            _ => false,
        }
    }

    fn sniff_pbp<R: Read + Seek>(r: &mut R) -> SniffOutcome {
        let Some(hdr) = read_at(r, 0, 0x28) else {
            return SniffOutcome::Unknown;
        };
        if &hdr[0..4] != b"\x00PBP" {
            return SniffOutcome::Unknown;
        }
        let sfo_off = u64::from(le32(&hdr, 0x08).unwrap_or(0));
        let icon_off = u64::from(le32(&hdr, 0x0C).unwrap_or(0));
        if icon_off <= sfo_off {
            return SniffOutcome::DefaultPsp;
        }
        let len = ((icon_off - sfo_off) as usize).min(MAX_SNIFF_READ);
        let sfo = read_up_to(r, sfo_off, len);
        let values = parse_sfo_strings(&sfo);
        let get = |k: &str| {
            values
                .iter()
                .find(|(key, _)| key == k)
                .map(|(_, v)| v.as_str())
                .unwrap_or("")
        };
        let category = get("CATEGORY").to_ascii_uppercase();
        let disc_id = get("DISC_ID").to_ascii_uppercase();
        if category == "ME" || PS1_SERIAL_PREFIXES.iter().any(|p| disc_id.starts_with(p)) {
            return SniffOutcome::Platform(PS1.to_owned());
        }
        if matches!(category.as_str(), "UG" | "MG" | "EG" | "HG") || is_psp_disc_id(&disc_id) {
            return SniffOutcome::Platform(PSP.to_owned());
        }
        SniffOutcome::DefaultPsp
    }

    fn sniff_wad<R: Read + Seek>(r: &mut R) -> SniffOutcome {
        let Some(hdr) = read_at(r, 0, 8) else {
            return SniffOutcome::Unknown;
        };
        if be32(&hdr, 0) == Some(0x20) && matches!(&hdr[4..6], b"Is" | b"ib") {
            return SniffOutcome::Platform(WIIWARE.to_owned());
        }
        SniffOutcome::Unknown
    }

    fn sniff_chd<R: Read + Seek>(r: &mut R, size: u64) -> SniffOutcome {
        let Some(hdr) = read_at(r, 0, 0x40) else {
            return SniffOutcome::Unknown;
        };
        if &hdr[0..8] != b"MComprHD" {
            return SniffOutcome::Unknown;
        }
        let version = be32(&hdr, 12).unwrap_or(0);
        let mut meta = match version {
            5.. => be64(&hdr, 0x30).unwrap_or(0),
            3 | 4 => be64(&hdr, 0x24).unwrap_or(0),
            _ => return SniffOutcome::Unknown,
        };
        for _ in 0..64 {
            if meta == 0 || meta >= size {
                break;
            }
            let Some(entry) = read_at(r, meta, 16) else {
                break;
            };
            if &entry[0..4] == b"CHGD" {
                return SniffOutcome::Platform(DREAMCAST.to_owned());
            }
            meta = be64(&entry, 8).unwrap_or(0);
        }
        SniffOutcome::Unknown
    }

    static CUE_FILE_RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"(?im)^\s*FILE\s+(?:"([^"]+)"|(\S+))\s+\w+"#).expect("valid cue file regex")
    });

    fn read_small_text(path: &Path) -> Option<String> {
        let file = File::open(path).ok()?;
        let mut buf = Vec::new();
        file.take(MAX_SNIFF_READ as u64)
            .read_to_end(&mut buf)
            .ok()?;
        Some(String::from_utf8_lossy(&buf).into_owned())
    }

    pub fn cue_targets_from_text(text: &str) -> Vec<String> {
        CUE_FILE_RE
            .captures_iter(text)
            .filter_map(|c| c.get(1).or_else(|| c.get(2)))
            .map(|m| m.as_str().trim().replace('\\', "/"))
            .collect()
    }

    pub fn m3u_targets_from_text(text: &str) -> Vec<String> {
        text.lines()
            .map(|l| l.trim().trim_start_matches('\u{feff}'))
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
            .map(|l| l.replace('\\', "/"))
            .collect()
    }

    pub fn cue_targets(cue: &Path) -> Vec<PathBuf> {
        let Some(text) = read_small_text(cue) else {
            return Vec::new();
        };
        let parent = cue.parent().unwrap_or(Path::new(""));
        cue_targets_from_text(&text)
            .into_iter()
            .map(|rel| parent.join(rel))
            .collect()
    }

    pub fn m3u_targets(m3u: &Path) -> Vec<PathBuf> {
        let Some(text) = read_small_text(m3u) else {
            return Vec::new();
        };
        let parent = m3u.parent().unwrap_or(Path::new(""));
        m3u_targets_from_text(&text)
            .into_iter()
            .map(|rel| {
                let p = Path::new(&rel);
                if p.is_absolute() {
                    p.to_path_buf()
                } else {
                    parent.join(rel)
                }
            })
            .collect()
    }

    pub fn sniff_reader<R: Read + Seek>(r: &mut R, ext: &str, size: u64) -> SniffOutcome {
        match ext {
            "iso" | "bin" | "img" => sniff_raw_image(r, ext, size),
            "cso" | "ciso" => sniff_ciso(r, ext),
            "pbp" => sniff_pbp(r),
            "wad" => sniff_wad(r),
            "chd" => sniff_chd(r, size),
            _ => SniffOutcome::Unknown,
        }
    }

    pub fn sniff_bytes(prefix: &[u8], ext: &str, size: u64) -> SniffOutcome {
        sniff_reader(&mut Cursor::new(prefix), ext, size)
    }

    fn sniff_file_sheet(path: &Path, ext: &str, depth: usize) -> Option<String> {
        if depth > MAX_SHEET_DEPTH {
            return None;
        }
        let targets = if ext == "cue" {
            cue_targets(path)
        } else {
            m3u_targets(path)
        };
        for target in targets.into_iter().take(4) {
            let name = target.file_name().and_then(|n| n.to_str()).unwrap_or("");
            let inner = longest_or_last_extension(name);
            if matches!(inner.as_str(), "cue" | "m3u") {
                if let Some(p) = sniff_file_sheet(&target, &inner, depth + 1) {
                    return Some(p);
                }
            } else if is_cascade_extension(&inner) {
                let mut file = match File::open(&target) {
                    Ok(f) => f,
                    Err(_) => continue,
                };
                let size = file.metadata().map(|m| m.len()).unwrap_or(0);
                match sniff_reader(&mut file, &inner, size) {
                    SniffOutcome::Platform(p) => return Some(p),
                    SniffOutcome::DefaultPsp => return Some(PSP.to_owned()),
                    SniffOutcome::Unknown => {}
                }
            } else if let Some(p) = console_rom_platform(&inner)
                && !p.is_empty()
            {
                return Some(p.to_owned());
            }
        }
        None
    }

    /// Layers 2 and 3 (plus the magic-confirmed PSP default) for `path` and `names`.
    pub fn hints_for(path: &Path, ext: &str, names: &[&str]) -> Option<DiscDetection> {
        if let Some(found) = folder_hint(path, ext) {
            return Some(found);
        }
        for name in names {
            if let Some(found) = serial_hint(name)
                && platform_fits_extension(&found.platform, ext)
            {
                return Some(found);
            }
        }
        None
    }

    /// Run Layers 1-3 for one file on disk.
    ///
    /// Returns `None` when the extension is not ambiguous or no layer decides.
    /// `.pbp`/`.cso` fall back to `"PSP"` only when their magic bytes are valid.
    pub fn detect_disc_platform(path: &Path) -> Option<DiscDetection> {
        let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let ext = longest_or_last_extension(name);
        if !is_cascade_extension(&ext) {
            return None;
        }
        let mut default_psp = false;
        if matches!(ext.as_str(), "cue" | "m3u") {
            if let Some(p) = sniff_file_sheet(path, &ext, 0) {
                return Some(DiscDetection::new(&p, "sheet"));
            }
        } else if let Ok(mut file) = File::open(path) {
            let size = file.metadata().map(|m| m.len()).unwrap_or(0);
            match sniff_reader(&mut file, &ext, size) {
                SniffOutcome::Platform(p) => return Some(DiscDetection::new(&p, "header")),
                SniffOutcome::DefaultPsp => default_psp = true,
                SniffOutcome::Unknown => {}
            }
        }
        if let Some(found) = hints_for(path, &ext, &[name]) {
            return Some(found);
        }
        if default_psp {
            return Some(DiscDetection::new(PSP, "header-default"));
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ext_set(values: &[&str]) -> HashSet<String> {
        values.iter().map(|value| (*value).to_owned()).collect()
    }

    #[test]
    fn match_extension_prefers_the_longest_declared_suffix() {
        // "p8.png" is an exported PICO-8 cartridge; a bare "png" would make
        // every cover image in a ROM tree a game.
        let declared = ext_set(&["p8", "p8.png"]);
        assert_eq!(
            match_extension("game.p8.png", &declared).as_deref(),
            Some("p8.png")
        );
        assert_eq!(
            match_extension("celeste.p8", &declared).as_deref(),
            Some("p8")
        );
        assert_eq!(
            match_extension("GAME.P8.PNG", &declared).as_deref(),
            Some("p8.png")
        );
        assert_eq!(match_extension("boxart.png", &declared), None);
        assert_eq!(match_extension("noextension", &declared), None);
        // A declared plain "png" still matches a plain image: the rule is the
        // definition's, not the matcher's.
        assert_eq!(
            match_extension("boxart.png", &ext_set(&["png"])).as_deref(),
            Some("png")
        );
    }

    #[test]
    fn stem_for_extension_drops_the_whole_matched_suffix() {
        assert_eq!(stem_for_extension("game.p8.png", Some("p8.png")), "game");
        assert_eq!(stem_for_extension("celeste.p8", Some("p8")), "celeste");
        assert_eq!(stem_for_extension("mario.nes", None), "mario");
    }

    #[test]
    fn a_firmware_directory_is_not_hashed() {
        let dir = tempfile::tempdir().expect("temp dir");
        let empty = dir.path().join("dev_flash");
        fs::create_dir_all(&empty).expect("dir");
        // A stale pin on a directory must not make a real install fail.
        assert!(!declared_path_ok(&empty, Some("0".repeat(40).as_str())));

        let populated = dir.path().join("full_flash");
        fs::create_dir_all(populated.join("vsh/etc")).expect("dir");
        fs::write(populated.join("vsh/etc/version.txt"), "4.90").expect("file");
        assert!(declared_path_ok(&populated, Some("0".repeat(40).as_str())));

        let file = dir.path().join("scph1001.bin");
        fs::write(&file, b"bios").expect("file");
        let digest = hex::encode(Sha1::digest(b"bios"));
        assert!(declared_path_ok(&file, Some(&digest)));
        assert!(!declared_path_ok(&file, Some(&"1".repeat(40))));
        assert!(!declared_path_ok(&dir.path().join("missing"), None));
        assert!(declared_path_ok(&file, None));
    }

    #[cfg(not(windows))]
    #[test]
    fn a_core_in_another_platform_directory_is_not_missing() {
        // IN-25: retroarch-nes used to hardcode /usr/lib/libretro, so a core
        // installed in the user's RetroArch config (Flatpak, per-user, or a
        // distribution with /usr/lib64) was reported as missing.
        let dir = tempfile::tempdir().expect("temp dir");
        let home = dir.path();
        let cores = if cfg!(target_os = "macos") {
            home.join("Library")
                .join("Application Support")
                .join("RetroArch")
                .join("cores")
        } else {
            home.join(".config").join("retroarch").join("cores")
        };
        fs::create_dir_all(&cores).expect("cores dir");
        let name = libretro_core_filename("fceumm_libretro.so");
        fs::write(cores.join(&name), b"core").expect("core file");

        let adapter = Adapter {
            adapter_id: "retroarch-nes".into(),
            retroarch_core: "fceumm_libretro.so".into(),
            core_path: Some(format!("/nonexistent/{name}")),
            ..Adapter::default()
        };
        assert_eq!(
            retroarch_core_file_in(&adapter, Some(home)),
            Some(cores.join(&name))
        );

        // The declared path still wins when it exists.
        let declared = home.join(&name);
        fs::write(&declared, b"core").expect("declared core");
        let with_literal = Adapter {
            core_path: Some(declared.to_string_lossy().into_owned()),
            ..adapter.clone()
        };
        assert_eq!(
            retroarch_core_file_in(&with_literal, Some(home)),
            Some(declared)
        );

        // A core that exists nowhere is still reported as the missing path.
        fs::remove_file(cores.join(&name)).expect("remove core");
        assert_eq!(
            retroarch_core_file_in(&adapter, Some(home)),
            Some(PathBuf::from(format!("/nonexistent/{name}")))
        );
        // No declared core path means nothing to verify.
        let no_core = Adapter {
            core_path: None,
            ..adapter.clone()
        };
        assert_eq!(retroarch_core_file_in(&no_core, Some(home)), None);
    }

    #[test]
    fn the_bundled_pico8_definition_does_not_claim_png() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let adapters = load_adapters(&root, None);
        let pico8 = adapters
            .iter()
            .find(|a| a.adapter_id == "pico8-pico8")
            .expect("pico8 definition");
        assert!(pico8.extensions.iter().any(|e| e == "p8.png"));
        assert!(!pico8.extensions.iter().any(|e| e == "png"));
        let rpcs3 = adapters
            .iter()
            .find(|a| a.adapter_id == "rpcs3-ps3")
            .expect("rpcs3 definition");
        let firmware = rpcs3.firmware_path.as_deref().expect("firmware path");
        assert!(firmware.ends_with("dev_flash"));
        assert!(
            rpcs3.firmware_sha1.is_none(),
            "dev_flash is a directory: a pinned file SHA-1 can never be satisfied"
        );
    }

    #[test]
    fn a_scalar_value_ending_with_a_colon_stays_a_scalar() {
        // RH-137: `strip_suffix(':')` ran before the split, so `label: RetroArch:` was
        // read as a nested block key named "label: RetroArch" with a null value.
        let data = parse_yaml_def(
            "label: RetroArch:\nversion: 1\nstate:\n  kind: retroarch\n  template:\n    - \"-L {retroarch_core}\"\n",
        )
        .expect("parse");
        assert_eq!(data.get("label"), Some(&json!("RetroArch:")));
        assert_eq!(data.get("version"), Some(&json!(1)));
        assert_eq!(
            data.get("state").and_then(|s| s.get("kind")),
            Some(&json!("retroarch"))
        );
        assert!(
            data.get("state")
                .and_then(|s| s.get("template"))
                .and_then(Value::as_array)
                .is_some_and(|a| a.len() == 1),
            "nested list must still parse: {data:?}"
        );
        // A block key still becomes a nested map.
        let nested = parse_yaml_def("input:\n  keyboard: 1\n").expect("parse");
        assert_eq!(
            nested.get("input").and_then(|v| v.get("keyboard")),
            Some(&json!(1))
        );
    }

    #[test]
    fn a_flatpak_wrapped_launch_still_identifies_its_emulator() {
        // RH-137: `["flatpak", "run", <app-id>, ...]` reports "flatpak" as argv[0], so
        // managed emulator settings were skipped entirely.
        let game = json!({});
        let retroarch = vec![
            "flatpak".to_owned(),
            "run".to_owned(),
            "org.libretro.RetroArch".to_owned(),
            "-L".to_owned(),
            "snes9x_libretro.so".to_owned(),
            "/roms/game.sfc".to_owned(),
        ];
        assert_eq!(launch_emulator_id(&game, &retroarch), "retroarch");
        let mame = vec![
            "/usr/bin/flatpak".to_owned(),
            "run".to_owned(),
            "--arch=x86_64".to_owned(),
            "org.mamedev.MAME".to_owned(),
            "mk2.zip".to_owned(),
        ];
        assert_eq!(launch_emulator_id(&game, &mame), "mame");
        // An explicit field still wins.
        assert_eq!(
            launch_emulator_id(&json!({"emulator_id": "mame"}), &retroarch),
            "mame"
        );
        // Unknown Flatpak apps stay unidentified instead of guessing.
        assert_eq!(
            launch_emulator_id(
                &game,
                &[
                    "flatpak".to_owned(),
                    "run".to_owned(),
                    "net.example.App".to_owned()
                ]
            ),
            ""
        );
    }

    fn iso_with_root(
        system_id: &str,
        root: &[(&str, &[u8])],
        sector: usize,
        off: usize,
    ) -> Vec<u8> {
        let sectors = 24 + root.len();
        let mut logical = vec![vec![0u8; 2048]; sectors];
        let pvd = &mut logical[16];
        pvd[0] = 1;
        pvd[1..6].copy_from_slice(b"CD001");
        let sid = format!("{system_id:<32}");
        pvd[8..40].copy_from_slice(&sid.as_bytes()[..32]);
        let mut rootrec = vec![0u8; 34];
        rootrec[0] = 34;
        rootrec[2..6].copy_from_slice(&20u32.to_le_bytes());
        rootrec[10..14].copy_from_slice(&2048u32.to_le_bytes());
        pvd[156..190].copy_from_slice(&rootrec);
        let mut dir = Vec::new();
        for (i, (name, data)) in root.iter().enumerate() {
            let lba = 21 + i as u32;
            let ident = format!("{name};1");
            let len = 33 + ident.len() + (ident.len() + 1) % 2;
            let mut rec = vec![0u8; len];
            rec[0] = len as u8;
            rec[2..6].copy_from_slice(&lba.to_le_bytes());
            rec[10..14].copy_from_slice(&(data.len() as u32).to_le_bytes());
            rec[32] = ident.len() as u8;
            rec[33..33 + ident.len()].copy_from_slice(ident.as_bytes());
            dir.extend_from_slice(&rec);
            logical[lba as usize][..data.len()].copy_from_slice(data);
        }
        logical[20][..dir.len()].copy_from_slice(&dir);
        let mut out = Vec::new();
        for s in logical {
            if sector == 2048 {
                out.extend_from_slice(&s);
            } else {
                let mut raw = vec![0u8; sector];
                raw[1..11].fill(0xFF);
                raw[off..off + 2048].copy_from_slice(&s);
                out.extend_from_slice(&raw);
            }
        }
        out
    }

    fn sniff_platform(bytes: &[u8], ext: &str) -> Option<String> {
        match rom_detect::sniff_bytes(bytes, ext, bytes.len() as u64) {
            rom_detect::SniffOutcome::Platform(p) => Some(p),
            _ => None,
        }
    }

    #[test]
    fn rom_detect_sniffs_iso9660_console_magics_cso_pbp_wad_and_chd() {
        use flate2::Compression;
        use flate2::write::DeflateEncoder;
        use std::io::Write;

        let psp = iso_with_root("", &[("PSP_GAME", b""), ("UMD_DATA.BIN", b"x")], 2048, 0);
        assert_eq!(sniff_platform(&psp, "iso").as_deref(), Some("PSP"));
        let ps2 = iso_with_root(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT2 = cdrom0:\\SLUS_203.12;1")],
            2048,
            0,
        );
        assert_eq!(
            sniff_platform(&ps2, "iso").as_deref(),
            Some("PlayStation 2")
        );
        let ps1 = iso_with_root(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT = cdrom:\\SCUS_944.55;1")],
            2352,
            24,
        );
        assert_eq!(sniff_platform(&ps1, "bin").as_deref(), Some("PlayStation"));
        let ps3 = iso_with_root("", &[("PS3_DISC.SFB", b"x")], 2048, 0);
        assert_eq!(
            sniff_platform(&ps3, "iso").as_deref(),
            Some("PlayStation 3")
        );
        let x360 = iso_with_root("", &[("DEFAULT.XEX", b"x")], 2048, 0);
        assert_eq!(sniff_platform(&x360, "iso").as_deref(), Some("Xbox 360"));

        let mut gc = vec![0u8; 0x100];
        gc[0x1C..0x20].copy_from_slice(&0xC233_9F3Du32.to_be_bytes());
        assert_eq!(sniff_platform(&gc, "iso").as_deref(), Some("GameCube"));
        let mut wii = vec![0u8; 0x100];
        wii[0x18..0x1C].copy_from_slice(&0x5D1C_9EA3u32.to_be_bytes());
        assert_eq!(sniff_platform(&wii, "iso").as_deref(), Some("Wii"));
        let mut wbfs = b"WBFS".to_vec();
        wbfs.resize(0x40, 0);
        assert_eq!(sniff_platform(&wbfs, "iso").as_deref(), Some("Wii"));
        let mut wad = vec![0u8; 16];
        wad[0..4].copy_from_slice(&0x20u32.to_be_bytes());
        wad[4..6].copy_from_slice(b"Is");
        assert_eq!(sniff_platform(&wad, "wad").as_deref(), Some("WiiWare"));
        let mut dc = vec![0u8; 0x40];
        dc[0x10..0x1F].copy_from_slice(b"SEGA SEGAKATANA");
        assert_eq!(
            sniff_platform(&dc, "bin").as_deref(),
            Some("Sega Dreamcast")
        );
        let mut sat = vec![0u8; 0x40];
        sat[0..15].copy_from_slice(b"SEGA SEGASATURN");
        assert_eq!(sniff_platform(&sat, "bin").as_deref(), Some("Sega Saturn"));
        let mut scd = vec![0u8; 0x40];
        scd[0..14].copy_from_slice(b"SEGADISCSYSTEM");
        assert_eq!(sniff_platform(&scd, "bin").as_deref(), Some("Sega CD"));
        let mut md = vec![0u8; 0x200];
        md[0x100..0x10F].copy_from_slice(b"SEGA MEGA DRIVE");
        assert_eq!(sniff_platform(&md, "bin").as_deref(), Some("Sega Genesis"));
        let mut tdo = vec![0u8; 0x40];
        tdo[0..7].copy_from_slice(b"\x01\x5a\x5a\x5a\x5a\x5a\x01");
        assert_eq!(sniff_platform(&tdo, "iso").as_deref(), Some("3DO"));
        let mut xbox = vec![0u8; 0x10100];
        xbox[0x10000..0x10014].copy_from_slice(b"MICROSOFT*XBOX*MEDIA");
        assert_eq!(sniff_platform(&xbox, "iso").as_deref(), Some("Xbox"));

        // Compressed CSO wrapping a PSP ISO.
        let bs = 2048usize;
        let blocks = psp.len().div_ceil(bs);
        let mut cso = Vec::new();
        cso.extend_from_slice(b"CISO");
        cso.extend_from_slice(&0x18u32.to_le_bytes());
        cso.extend_from_slice(&(psp.len() as u64).to_le_bytes());
        cso.extend_from_slice(&(bs as u32).to_le_bytes());
        cso.extend_from_slice(&[1, 0, 0, 0]);
        let idx_at = cso.len();
        cso.resize(idx_at + (blocks + 1) * 4, 0);
        let mut index = Vec::new();
        for chunk in psp.chunks(bs) {
            index.push(cso.len() as u32);
            let mut enc = DeflateEncoder::new(Vec::new(), Compression::default());
            enc.write_all(chunk).unwrap();
            cso.extend_from_slice(&enc.finish().unwrap());
        }
        index.push(cso.len() as u32);
        for (i, v) in index.iter().enumerate() {
            cso[idx_at + i * 4..idx_at + i * 4 + 4].copy_from_slice(&v.to_le_bytes());
        }
        assert_eq!(sniff_platform(&cso, "cso").as_deref(), Some("PSP"));

        // Dolphin CISO.
        let mut ciso = b"CISO".to_vec();
        ciso.extend_from_slice(&0x20_0000u32.to_le_bytes());
        ciso.resize(0x8400, 0);
        ciso[0x801C..0x8020].copy_from_slice(&0xC233_9F3Du32.to_be_bytes());
        assert_eq!(sniff_platform(&ciso, "ciso").as_deref(), Some("GameCube"));

        // PBP PARAM.SFO (PS1 vs PSP).
        let make_pbp = |entries: &[(&str, &str)]| -> Vec<u8> {
            let mut keys = Vec::new();
            let mut vals = Vec::new();
            let mut idx = Vec::new();
            for (k, v) in entries {
                let ko = keys.len() as u16;
                keys.extend_from_slice(k.as_bytes());
                keys.push(0);
                let vo = vals.len() as u32;
                let mut vb = v.as_bytes().to_vec();
                vb.push(0);
                let len = vb.len() as u32;
                vals.extend_from_slice(&vb);
                idx.extend_from_slice(&ko.to_le_bytes());
                idx.extend_from_slice(&0x0204u16.to_le_bytes());
                idx.extend_from_slice(&len.to_le_bytes());
                idx.extend_from_slice(&len.to_le_bytes());
                idx.extend_from_slice(&vo.to_le_bytes());
            }
            let kt = 20 + idx.len();
            let dt = kt + keys.len();
            let mut sfo = b"\x00PSF".to_vec();
            sfo.extend_from_slice(&0x0101u32.to_le_bytes());
            sfo.extend_from_slice(&(kt as u32).to_le_bytes());
            sfo.extend_from_slice(&(dt as u32).to_le_bytes());
            sfo.extend_from_slice(&(entries.len() as u32).to_le_bytes());
            sfo.extend_from_slice(&idx);
            sfo.extend_from_slice(&keys);
            sfo.extend_from_slice(&vals);
            let mut pbp = b"\x00PBP".to_vec();
            pbp.extend_from_slice(&0x0001_0000u32.to_le_bytes());
            let so = 0x28u32;
            let io = so + sfo.len() as u32;
            pbp.extend_from_slice(&so.to_le_bytes());
            for _ in 0..7 {
                pbp.extend_from_slice(&io.to_le_bytes());
            }
            pbp.extend_from_slice(&sfo);
            pbp
        };
        assert_eq!(
            sniff_platform(&make_pbp(&[("CATEGORY", "ME")]), "pbp").as_deref(),
            Some("PlayStation")
        );
        assert_eq!(
            sniff_platform(&make_pbp(&[("DISC_ID", "ULUS10041")]), "pbp").as_deref(),
            Some("PSP")
        );
        // Invalid magic in .pbp/.cso returns Unknown (does not force PSP).
        assert!(matches!(
            rom_detect::sniff_bytes(b"notpbp", "pbp", 6),
            rom_detect::SniffOutcome::Unknown
        ));
        assert!(matches!(
            rom_detect::sniff_bytes(b"notcso", "cso", 6),
            rom_detect::SniffOutcome::Unknown
        ));

        // CHD GD-ROM metadata -> Sega Dreamcast.
        let mut chd = vec![0u8; 0x200];
        chd[0..8].copy_from_slice(b"MComprHD");
        chd[12..16].copy_from_slice(&5u32.to_be_bytes());
        chd[0x30..0x38].copy_from_slice(&0x100u64.to_be_bytes());
        chd[0x100..0x104].copy_from_slice(b"CHGD");
        assert_eq!(
            sniff_platform(&chd, "chd").as_deref(),
            Some("Sega Dreamcast")
        );
    }

    #[test]
    fn rom_detect_folder_hints_and_priority_ordering() {
        assert_eq!(
            rom_detect::folder_hint(Path::new("/roms/PlayStation/PSP/game.iso"), "iso")
                .unwrap()
                .platform,
            "PSP"
        );
        // Underscores are not split (so temp dir names don't trigger false slugs).
        assert_eq!(rom_detect::folder_name_platform("tmp_psp_test"), None);
        assert_eq!(
            rom_detect::serial_hint("ULUS-10041 Lumines.iso")
                .unwrap()
                .platform,
            "PSP"
        );
        assert_eq!(
            rom_detect::serial_hint("Game [PS2].iso").unwrap().platform,
            "PlayStation 2"
        );

        let dir = tempfile::tempdir().unwrap();
        let psp_dir = dir.path().join("psp");
        fs::create_dir_all(&psp_dir).unwrap();
        let iso = psp_dir.join("game.iso");
        fs::write(&iso, vec![0u8; 4096]).unwrap();

        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let adapters = load_adapters(&repo_root, None);
        let plat_map = build_platform_by_extension(&adapters);
        // duckstation-psx (recommended, priority 10) beats dolphin-iso (priority 30) on .iso.
        assert_eq!(
            plat_map.get(".iso").map(String::as_str),
            Some("PlayStation")
        );
        // scan_folder respects folder detection when emulator_id is empty, and respects
        // explicit emulator_id when provided.
        let auto = scan_folder(dir.path(), &adapters, None, true).unwrap();
        assert_eq!(auto[0]["platform"], json!("PSP"));
        let forced = scan_folder(
            dir.path(),
            &adapters,
            Some("org.duckstation.DuckStation"),
            true,
        )
        .unwrap();
        assert_eq!(forced[0]["platform"], json!("PlayStation"));
        // .chd is in AMBIGUOUS_DISC_EXTENSIONS and ppsspp-psp.yaml lists chd.
        assert!(platform_options_for_extension(".chd", &adapters).contains(&"PSP".to_owned()));
    }
}
