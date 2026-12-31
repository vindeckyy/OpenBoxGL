//! Plugin-provided storefronts (`pkg/parity/parity_plugin_storefront.py`).

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use openbox_platform::{split_command, which};
use serde_json::{Map, Value, json};
use url::Url;

use crate::host::{
    clean_plugin_game_fields, list_plugins, plugin_permission_grants,
    plugin_settings_values_public, run_plugin_hook,
};

pub const MAX_PAGES: usize = 20;
pub const MAX_ENTRIES: usize = 2000;
pub const MAX_ID_LENGTH: usize = 160;
pub const MAX_TEXT_LENGTH: usize = 300;
pub const MAX_URI_LENGTH: usize = 2000;
pub const MAX_PLATFORM_LENGTH: usize = 40;
pub const MAX_CURSOR_LENGTH: usize = 200;
pub const MAX_SETTINGS_KEYS: usize = 128;

const STORE_TEXT_FIELDS: &[&str] = &["path", "launch", "install_dir"];
const LAUNCH_INTERPRETERS: &[&str] = &[
    "sh",
    "sh.exe",
    "bash",
    "bash.exe",
    "zsh",
    "dash",
    "fish",
    "ksh",
    "csh",
    "tcsh",
    "pwsh",
    "pwsh.exe",
    "powershell",
    "powershell.exe",
    "cmd",
    "cmd.exe",
    "python",
    "python3",
    "python.exe",
    "perl",
    "ruby",
    "node",
    "nodejs",
    "env",
    "osascript",
    "busybox",
    "wscript",
    "wscript.exe",
    "cscript",
    "cscript.exe",
    "mshta",
    "mshta.exe",
    "rundll32",
    "rundll32.exe",
    "regsvr32",
    "regsvr32.exe",
    "msiexec",
    "msiexec.exe",
];
const INTERPRETER_PREFIXES: &[&str] = &[
    "python", "perl", "ruby", "node", "bash", "zsh", "ksh", "pwsh", "lua", "php",
];
const SYSTEM_LAUNCH_ALLOW: &[&str] = &[
    "open",
    "xdg-open",
    "steam",
    "steam.exe",
    "lutris",
    "heroic",
    "heroic.exe",
];
const SYSTEM_BIN_DIRS: &[&str] = &[
    "/bin",
    "/sbin",
    "/usr/bin",
    "/usr/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/run/current-system/sw/bin",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "c:/windows/system32",
    "c:/windows/syswow64",
    "c:/windows",
];
const NETWORK_ERROR: &str = "Grant network access to this plugin first.";

pub fn plugin_manifest(plugins_dir: &Path, plugin_id: &str) -> Result<Map<String, Value>, String> {
    let wanted = plugin_id.trim();
    if wanted.is_empty() {
        return Err("A plugin id is required.".to_owned());
    }
    for item in list_plugins(plugins_dir) {
        let Some(manifest) = item.as_object() else {
            continue;
        };
        if manifest.get("id").and_then(Value::as_str) != Some(wanted) {
            continue;
        }
        if !manifest
            .get("valid")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            let err = manifest
                .get("error")
                .and_then(Value::as_str)
                .unwrap_or("unknown error");
            return Err(format!("Plugin is invalid: {err}."));
        }
        if !manifest
            .get("enabled")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            return Err("Plugin is disabled.".to_owned());
        }
        return Ok(manifest.clone());
    }
    Err(format!("Unknown plugin: {wanted}."))
}

pub fn require_plugin_capability(
    manifest: &Map<String, Value>,
    capability: &str,
) -> Result<Map<String, Value>, String> {
    manifest
        .get("capabilities")
        .and_then(Value::as_object)
        .and_then(|c| c.get(capability))
        .and_then(Value::as_object)
        .cloned()
        .ok_or_else(|| format!("Plugin does not declare the {capability} capability."))
}

pub fn require_network_grant(
    manifest: &Map<String, Value>,
    plugins_dir: &Path,
) -> Result<(), String> {
    let declared = manifest
        .get("permissions")
        .and_then(Value::as_array)
        .is_some_and(|a| a.iter().any(|v| v.as_str() == Some("network")));
    if !declared {
        return Err("Plugin does not declare network access.".to_owned());
    }
    let mut granted: HashSet<String> = manifest
        .get("granted_permissions")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    if granted.is_empty()
        && let Some(id) = manifest.get("id").and_then(Value::as_str)
    {
        granted.extend(plugin_permission_grants(plugins_dir, id));
    }
    if !granted.contains("network") {
        return Err(NETWORK_ERROR.to_owned());
    }
    Ok(())
}

fn clean_settings_override(settings: Option<&Value>) -> Result<Map<String, Value>, String> {
    let Some(val) = settings else {
        return Ok(Map::new());
    };
    if val.is_null() {
        return Ok(Map::new());
    }
    let Some(obj) = val.as_object() else {
        return Err("Plugin storefront settings must be an object.".to_owned());
    };
    let mut out = Map::new();
    for (k, v) in obj.iter().take(MAX_SETTINGS_KEYS) {
        out.insert(k.chars().take(80).collect(), v.clone());
    }
    Ok(out)
}

pub fn list_storefront_plugins(plugins_dir: &Path) -> Vec<Value> {
    let mut items = Vec::new();
    for item in list_plugins(plugins_dir) {
        let Some(manifest) = item.as_object() else {
            continue;
        };
        if !manifest
            .get("valid")
            .and_then(Value::as_bool)
            .unwrap_or(false)
            || !manifest
                .get("enabled")
                .and_then(Value::as_bool)
                .unwrap_or(false)
        {
            continue;
        }
        let Some(cap) = manifest
            .get("capabilities")
            .and_then(Value::as_object)
            .and_then(|c| c.get("storefront"))
            .and_then(Value::as_object)
        else {
            continue;
        };
        let values = plugin_settings_values_public(plugins_dir, manifest);
        let granted = manifest
            .get("granted_permissions")
            .and_then(Value::as_array)
            .is_some_and(|a| a.iter().any(|v| v.as_str() == Some("network")));
        let cap_name = cap
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .or_else(|| manifest.get("name").and_then(Value::as_str))
            .unwrap_or("");
        items.push(json!({
            "plugin_id": manifest.get("id").and_then(Value::as_str).unwrap_or(""),
            "id": cap.get("id").and_then(Value::as_str).unwrap_or(""),
            "name": cap_name,
            "platform": cap.get("platform").and_then(Value::as_str).unwrap_or(""),
            "settings_schema": manifest.get("settings").filter(|v| v.is_object()).cloned().unwrap_or_else(|| json!({"type": "object", "properties": {}})),
            "settings_values": values,
            "permission_granted": granted,
            "enabled": true,
        }));
    }
    items
}

fn https_uri(val: Option<&Value>) -> String {
    let Some(raw) = val.and_then(Value::as_str) else {
        return String::new();
    };
    let candidate = raw.trim();
    if candidate.is_empty() || candidate.len() > MAX_URI_LENGTH {
        return String::new();
    }
    let Ok(parsed) = Url::parse(candidate) else {
        return String::new();
    };
    if parsed.scheme() != "https"
        || parsed.host_str().is_none()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
    {
        return String::new();
    }
    candidate.to_owned()
}

fn text_field(val: Option<&Value>, limit: usize) -> String {
    match val {
        Some(Value::String(s)) => s.trim().chars().take(limit).collect(),
        Some(Value::Number(n)) => n.to_string().chars().take(limit).collect(),
        _ => String::new(),
    }
}

const URI_OPENERS: &[&str] = &["open", "xdg-open"];
const ALLOWED_URI_PREFIXES: &[&str] = &[
    "https://",
    "steam://",
    "com.epicgames.launcher://",
    "lutris:",
    "heroic://",
];
const SCRIPT_EXTENSIONS: &[&str] = &[
    "sh", "bash", "zsh", "fish", "bat", "cmd", "ps1", "command", "vbs", "js", "jse", "wsf", "hta",
    "py", "pl", "rb",
];

fn is_interpreter_name(raw: &str) -> bool {
    let low = raw.to_ascii_lowercase();
    if LAUNCH_INTERPRETERS.contains(&low.as_str()) {
        return true;
    }
    let stem = low.strip_suffix(".exe").unwrap_or(&low);
    if LAUNCH_INTERPRETERS.contains(&stem) {
        return true;
    }
    INTERPRETER_PREFIXES.iter().any(|prefix| {
        stem.strip_prefix(prefix).is_some_and(|rest| {
            rest.is_empty() || matches!(rest.as_bytes()[0], b'0'..=b'9' | b'.' | b'-')
        })
    })
}

fn is_valid_flatpak_app_id(app_id: &str) -> bool {
    let parts: Vec<&str> = app_id.split('.').collect();
    parts.len() >= 3
        && parts.iter().all(|part| {
            !part.is_empty()
                && part
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        })
}

fn clean_flatpak_launch(parts: &[String]) -> Result<(), String> {
    if parts.len() < 3 || parts[1] != "run" {
        return Err(
            "Plugin flatpak launch commands may only use `flatpak run <app-id>`.".to_owned(),
        );
    }
    if parts[2].starts_with('-') || !is_valid_flatpak_app_id(&parts[2]) {
        return Err("Plugin flatpak launch command requires a valid app id.".to_owned());
    }
    for extra in &parts[3..] {
        let low = extra.to_ascii_lowercase();
        for forbidden in [
            "--command",
            "--filesystem",
            "--env",
            "--socket",
            "--talk-name",
            "--own-name",
            "--device",
            "--share",
            "--unshare",
        ] {
            if low.starts_with(forbidden) {
                return Err(
                    "Plugin flatpak launch commands may not override sandbox permissions."
                        .to_owned(),
                );
            }
        }
    }
    Ok(())
}

/// Reject plugin-supplied game `path` values that point to a script, interpreter,
/// or disallowed system binary (RH-04 / RH-05).
pub(crate) fn clean_plugin_path(raw: &str, has_launch: bool) -> Result<String, String> {
    let text = raw.trim();
    if text.is_empty() {
        return Ok(String::new());
    }
    let candidate = Path::new(text);
    if let Some(ext) = candidate.extension().and_then(|e| e.to_str())
        && SCRIPT_EXTENSIONS.contains(&ext.to_ascii_lowercase().as_str())
    {
        return Err("Plugin game path cannot point to a script.".to_owned());
    }
    let resolved = openbox_platform::resolve_non_strict(candidate);
    if let Some(ext) = resolved.extension().and_then(|e| e.to_str())
        && SCRIPT_EXTENSIONS.contains(&ext.to_ascii_lowercase().as_str())
    {
        return Err("Plugin game path cannot point to a script.".to_owned());
    }
    let cand_name = candidate.file_name().and_then(|n| n.to_str()).unwrap_or("");
    let res_name = resolved.file_name().and_then(|n| n.to_str()).unwrap_or("");
    if is_interpreter_name(cand_name) || is_interpreter_name(res_name) {
        return Err("Plugin game path cannot point to a shell or interpreter.".to_owned());
    }
    if !has_launch && let Some(parent) = resolved.parent() {
        let p = parent
            .to_string_lossy()
            .replace('\\', "/")
            .to_ascii_lowercase();
        if SYSTEM_BIN_DIRS.contains(&p.as_str())
            && !SYSTEM_LAUNCH_ALLOW.contains(&res_name.to_ascii_lowercase().as_str())
        {
            return Err("Plugin game path cannot point to a system binary.".to_owned());
        }
    }
    Ok(text.to_owned())
}

/// Collapse `.` and `..` components without following symlinks, so a symlinked
/// system binary (e.g. Ubuntu's `/usr/bin/cat -> /usr/lib/cargo/bin/coreutils/cat`)
/// is still recognized as residing in `/usr/bin`.
fn lexical_normalize(path: &Path) -> PathBuf {
    use std::path::Component;
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn is_uri_opener(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    let stem = lower.strip_suffix(".exe").unwrap_or(&lower);
    URI_OPENERS.contains(&stem)
}

/// Resolve the program a launch command starts: bare names through `PATH`, paths
/// through both lexical normalization and the symlink-aware resolver, so the
/// allowlist cannot be bypassed by relative components or links (including
/// distro symlinked coreutils).
fn launch_program(first: &str) -> (String, Option<PathBuf>, Option<PathBuf>) {
    let path = Path::new(first);
    if path.is_absolute() || first.contains('/') || first.contains('\\') {
        let lexical = lexical_normalize(path);
        let resolved = openbox_platform::resolve_non_strict(path);
        let name = resolved
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_lowercase();
        (name, Some(lexical), Some(resolved))
    } else {
        let resolved = which(first).map(|p| openbox_platform::resolve_non_strict(&p));
        let name = resolved
            .as_ref()
            .and_then(|p| p.file_name())
            .and_then(|n| n.to_str())
            .map(str::to_lowercase)
            .unwrap_or_else(|| first.to_lowercase());
        (name, None, resolved)
    }
}

pub fn clean_launch(command: &str) -> Result<String, String> {
    let trimmed = command.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let parts = split_command(trimmed)?;
    let Some(first) = parts.first() else {
        return Ok(String::new());
    };
    let (name, lexical, resolved) = launch_program(first);
    if is_interpreter_name(first) || is_interpreter_name(&name) {
        return Err("Plugin launch command cannot start a shell or interpreter.".to_owned());
    }
    for candidate in [lexical.as_ref(), resolved.as_ref()].into_iter().flatten() {
        let cname = candidate
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_lowercase();
        if let Some(parent) = candidate.parent() {
            let p = parent
                .to_string_lossy()
                .replace('\\', "/")
                .to_ascii_lowercase();
            let in_system = SYSTEM_BIN_DIRS.contains(&p.as_str());
            let allowed = SYSTEM_LAUNCH_ALLOW.contains(&cname.as_str()) || cname == "flatpak";
            if in_system && !allowed {
                return Err("Plugin launch command cannot run a system binary.".to_owned());
            }
        }
        if let Some(ext) = candidate.extension().and_then(|e| e.to_str())
            && SCRIPT_EXTENSIONS.contains(&ext.to_lowercase().as_str())
        {
            return Err("Plugin launch command cannot execute a script.".to_owned());
        }
    }
    if name == "flatpak" {
        clean_flatpak_launch(&parts)?;
    }
    if is_uri_opener(first) || is_uri_opener(&name) {
        // Require exactly one approved URI argument so `-a /bin/sh` or extra
        // local file arguments cannot hitchhike on `open`/`xdg-open` (RH-05 / NEW-RHD-03).
        if parts.len() != 2 || parts[1].starts_with('-') {
            return Err(
                "Plugin launch command may only open a single approved store URI.".to_owned(),
            );
        }
        let lower = parts[1].to_ascii_lowercase();
        if !ALLOWED_URI_PREFIXES
            .iter()
            .any(|prefix| lower.starts_with(prefix))
        {
            return Err("Plugin launch command may only open approved store URIs.".to_owned());
        }
    }
    Ok(trimmed.to_owned())
}

fn clean_entry(
    raw: &Map<String, Value>,
    manifest: &Map<String, Value>,
    capability: &Map<String, Value>,
) -> Option<Map<String, Value>> {
    let their_id = match raw.get("id").or_else(|| raw.get("game_id")) {
        Some(Value::String(s)) if !s.trim().is_empty() => {
            s.trim().chars().take(MAX_ID_LENGTH).collect::<String>()
        }
        Some(Value::Number(n)) => n
            .as_i64()
            .or_else(|| n.as_f64().map(|f| f as i64))?
            .to_string(),
        _ => return None,
    };
    let name = text_field(raw.get("name"), 200);
    if name.is_empty() {
        return None;
    }
    let (installed, installed_known) = match raw.get("installed") {
        Some(Value::Bool(b)) => (*b, true),
        Some(Value::Number(n)) if n.as_i64() == Some(0) => (false, true),
        Some(Value::Number(n)) if n.as_i64() == Some(1) => (true, true),
        _ => (false, false),
    };
    let mut platform = text_field(raw.get("platform"), MAX_PLATFORM_LENGTH);
    if platform.is_empty() {
        platform = capability
            .get("platform")
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(MAX_PLATFORM_LENGTH)
            .collect();
    }
    let plugin_id = manifest.get("id").and_then(Value::as_str).unwrap_or("");
    let source = capability
        .get("name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            manifest
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
        })
        .unwrap_or(plugin_id);

    let mut entry = Map::new();
    entry.insert(
        "id".to_owned(),
        Value::String(
            format!("plugin:{plugin_id}:{their_id}")
                .chars()
                .take(MAX_ID_LENGTH)
                .collect(),
        ),
    );
    entry.insert("plugin_id".to_owned(), Value::String(plugin_id.to_owned()));
    entry.insert("plugin_store_id".to_owned(), Value::String(their_id));
    entry.insert("name".to_owned(), Value::String(name));
    entry.insert("source".to_owned(), Value::String(source.to_owned()));
    entry.insert("platform".to_owned(), Value::String(platform));
    entry.insert("installed".to_owned(), Value::Bool(installed));
    entry.insert("installed_known".to_owned(), Value::Bool(installed_known));
    entry.insert(
        "install_uri".to_owned(),
        Value::String(https_uri(raw.get("install_uri"))),
    );
    entry.insert(
        "repair_uri".to_owned(),
        Value::String(https_uri(raw.get("repair_uri"))),
    );
    entry.insert("store_catalog".to_owned(), Value::Bool(true));

    for key in STORE_TEXT_FIELDS {
        let val = raw
            .get(*key)
            .and_then(Value::as_str)
            .map(|s| s.trim().chars().take(MAX_URI_LENGTH).collect::<String>())
            .unwrap_or_default();
        entry.insert((*key).to_owned(), Value::String(val));
    }
    let launch_str = entry.get("launch").and_then(Value::as_str).unwrap_or("");
    let cleaned_launch = clean_launch(launch_str).ok()?;
    let has_launch = !cleaned_launch.is_empty();
    entry.insert("launch".to_owned(), Value::String(cleaned_launch));
    let path_str = entry.get("path").and_then(Value::as_str).unwrap_or("");
    let cleaned_path = clean_plugin_path(path_str, has_launch).ok()?;
    entry.insert("path".to_owned(), Value::String(cleaned_path));
    Some(entry)
}

type StorefrontRowsResult = (
    Map<String, Value>,
    Map<String, Value>,
    Vec<Map<String, Value>>,
);

#[allow(clippy::too_many_arguments)]
fn storefront_rows(
    plugins_dir: &Path,
    plugin_id: &str,
    settings: Option<&Value>,
    action: &str,
    collection: &str,
    cursor: &str,
    installed_only: bool,
    uninstalled_only: bool,
    timeout: u64,
    state: Option<&Value>,
    metadata_db: Option<&Path>,
    app_root: Option<&Path>,
) -> Result<StorefrontRowsResult, String> {
    let manifest = plugin_manifest(plugins_dir, plugin_id)?;
    let capability = require_plugin_capability(&manifest, "storefront")?;
    require_network_grant(&manifest, plugins_dir)?;
    let values = if settings.is_some_and(|s| !s.is_null()) {
        clean_settings_override(settings)?
    } else {
        plugin_settings_values_public(plugins_dir, &manifest)
    };
    let id = manifest["id"].as_str().unwrap_or(plugin_id);
    let mut entries = Vec::new();
    let mut next_cursor: String = cursor.trim().chars().take(MAX_CURSOR_LENGTH).collect();
    // Seed `seen` with the caller's cursor: a plugin that echoes it back as
    // `next_cursor` used to have the same page fetched twice before the cycle was
    // detected (PP-252).
    let mut seen: HashSet<String> = HashSet::new();
    if !next_cursor.is_empty() {
        seen.insert(next_cursor.clone());
    }
    let mut pages = 0usize;

    while pages < MAX_PAGES {
        let payload = json!({
            "action": action,
            "cursor": next_cursor,
            "settings": values,
            "installed_only": installed_only,
            "uninstalled_only": uninstalled_only,
        });
        let (res_opt, err) = run_plugin_hook(
            plugins_dir,
            id,
            "storefront",
            &payload,
            Some(timeout),
            state,
            metadata_db,
            app_root,
        );
        if !err.is_empty() {
            return Err(format!("Plugin storefront failed: {err}"));
        }
        let Some(result) = res_opt else {
            return Err("Plugin storefront must return a JSON object.".to_owned());
        };
        let alt = if collection == "games" {
            "entries"
        } else {
            "games"
        };
        let rows = result
            .get(collection)
            .or_else(|| result.get(alt))
            .and_then(Value::as_array)
            .ok_or_else(|| format!("Plugin storefront must return {{{collection}: [...]}}."))?;

        for raw in rows.iter().take(MAX_ENTRIES) {
            if let Some(obj) = raw.as_object() {
                entries.push(obj.clone());
            }
            if entries.len() >= MAX_ENTRIES {
                break;
            }
        }
        pages += 1;
        if entries.len() >= MAX_ENTRIES {
            break;
        }
        match result.get("next_cursor") {
            None | Some(Value::Null) => break,
            Some(Value::String(s)) => {
                let trimmed: String = s.trim().chars().take(MAX_CURSOR_LENGTH).collect();
                if trimmed.is_empty() {
                    break;
                }
                if !seen.insert(trimmed.clone()) {
                    return Err("Plugin storefront pagination repeated a cursor.".to_owned());
                }
                next_cursor = trimmed;
            }
            Some(_) => return Err("Storefront next_cursor must be text.".to_owned()),
        }
    }
    Ok((manifest, capability, entries))
}

#[allow(clippy::too_many_arguments)]
pub fn plugin_storefront_catalog(
    plugins_dir: &Path,
    plugin_id: &str,
    settings: Option<&Value>,
    cursor: &str,
    installed_only: bool,
    uninstalled_only: bool,
    timeout: u64,
    state: Option<&Value>,
    metadata_db: Option<&Path>,
    app_root: Option<&Path>,
) -> Result<Vec<Value>, String> {
    let (manifest, capability, rows) = storefront_rows(
        plugins_dir,
        plugin_id,
        settings,
        "catalog",
        "entries",
        cursor,
        installed_only,
        uninstalled_only,
        timeout,
        state,
        metadata_db,
        app_root,
    )?;
    let mut out = Vec::new();
    for raw in rows {
        if let Some(entry) = clean_entry(&raw, &manifest, &capability) {
            out.push(Value::Object(entry));
        }
        if out.len() >= MAX_ENTRIES {
            break;
        }
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
pub fn plugin_storefront_import(
    plugins_dir: &Path,
    plugin_id: &str,
    settings: Option<&Value>,
    installed_only: bool,
    uninstalled_only: bool,
    timeout: u64,
    state: Option<&Value>,
    metadata_db: Option<&Path>,
    app_root: Option<&Path>,
) -> Result<Vec<Value>, String> {
    let (manifest, capability, rows) = storefront_rows(
        plugins_dir,
        plugin_id,
        settings,
        "import",
        "games",
        "",
        installed_only,
        uninstalled_only,
        timeout,
        state,
        metadata_db,
        app_root,
    )?;
    let mid = manifest.get("id").and_then(Value::as_str).unwrap_or("");
    let mname = manifest
        .get("name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or(mid);

    let mut games = Vec::new();
    for raw in rows {
        let Some(entry) = clean_entry(&raw, &manifest, &capability) else {
            continue;
        };
        let known = entry
            .get("installed_known")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let installed = entry
            .get("installed")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if known {
            if installed_only && !installed {
                continue;
            }
            if uninstalled_only && installed {
                continue;
            }
        }
        let Ok(mut game) = clean_plugin_game_fields(&entry) else {
            continue;
        };
        let source = entry.get("source").and_then(Value::as_str).unwrap_or("");
        game.insert("game_id".to_owned(), entry["id"].clone());
        game.insert("source".to_owned(), Value::String(source.to_owned()));
        game.insert("collection".to_owned(), Value::String(source.to_owned()));
        game.insert("store_catalog".to_owned(), Value::Bool(true));
        game.insert("store_installed".to_owned(), Value::Bool(installed));
        game.insert("owned".to_owned(), Value::Bool(true));
        game.insert(
            "install_uri".to_owned(),
            entry
                .get("install_uri")
                .cloned()
                .unwrap_or_else(|| json!("")),
        );
        game.insert(
            "repair_uri".to_owned(),
            entry
                .get("repair_uri")
                .cloned()
                .unwrap_or_else(|| json!("")),
        );
        game.insert("plugin_source".to_owned(), Value::String(mid.to_owned()));
        game.insert(
            "plugin_source_name".to_owned(),
            Value::String(mname.to_owned()),
        );
        game.insert(
            "plugin_store_id".to_owned(),
            entry["plugin_store_id"].clone(),
        );
        if !installed
            && game
                .get("notes")
                .and_then(Value::as_str)
                .is_none_or(str::is_empty)
        {
            game.insert(
                "notes".to_owned(),
                Value::String(format!(
                    "Owned via {source}. Install or open the storefront page to get files locally."
                )),
            );
        }
        games.push(Value::Object(game));
    }
    Ok(games)
}
