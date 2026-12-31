//! Quick Resume & Moments state-capture plumbing (`pkg/parity/parity_resume.py`).
//!
//! Lives in `openbox-emulators` beside `defs.rs` and `settings.rs` (Work Package B1) so
//! launch resolution, managed emulator settings, and Quick Resume share one resolved
//! adapter, effective core, and precedence decision. Re-exported at
//! `openbox_integrations::resume` for backward compatibility.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::LazyLock;
use std::time::{SystemTime, UNIX_EPOCH};

use jiff::Timestamp;
use openbox_core::ApiError;
use openbox_io::{atomic_write_text, fsync_directory, set_mode};
use openbox_platform::home_dir;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha1::Sha1;
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::defs::{
    Adapter, LaunchPlan, StateConfig, apply_core_override, detect_adapter_for_platform,
    detect_adapter_prefix, effective_core_for_adapter, effective_launch_inputs, find_adapter,
};
use crate::settings::{retroarch_managed_config_lines, set_single_appendconfig};
use crate::tokens::{build_context, substitute_once};

pub const RESUME_DIRNAME: &str = "resume_states";
pub const STATE_META: &str = "state.json";
pub const RA_CONFIG_NAME: &str = "openbox-session.cfg";
pub const RESUME_BASENAME: &str = "resume";
pub const RESUME_SLOT: &str = "openbox-resume";
pub const CAPTURE_SLOT: &str = "openbox-session";
pub const ARCHIVE_DIRNAME: &str = "archive";
pub const MOMENTS_DIRNAME: &str = "moments";
pub const GENERATIONS_DIRNAME: &str = "generations";
pub const ARCHIVE_LIMIT: usize = 20;

/// Initial safety ceilings for state capture and validation (Work Package B3).
pub const MAX_STATE_FILE_BYTES: u64 = 256 * 1024 * 1024;
pub const MAX_SCAN_CANDIDATES: usize = 256;
pub const MAX_SCAN_DEPTH: usize = 4;

const STREAM_BUF_SIZE: usize = 64 * 1024;
const STATE_KINDS: &[&str] = &["retroarch", "adapter-cli", "config-override", "none"];

const EXCLUDED_STATE_EXTENSIONS: &[&str] = &[
    // Thumbnails / images — a newer .png is NEVER a state.
    "png", "jpg", "jpeg", "webp", "gif", "bmp", "ico", "svg", "tif", "tiff",
    // Configs, metadata, and text logs.
    "cfg", "ini", "conf", "json", "yaml", "yml", "toml", "xml", "txt", "log", "md",
    // Archives.
    "zip", "7z", "tar", "gz", "tgz", "bz2", "xz", "rar", "zst",
    // Temp / staging / lock files.
    "tmp", "part", "partial", "staging", "lock", "swp",
];

const RETROARCH_EXCLUDED_EXTENSIONS: &[&str] = &["srm", "rtc", "bsv", "lpl", "opt", "rmp"];

const RA_HARDCORE_EMULATORS: &[&str] = &[
    "retroarch",
    "org.libretro.retroarch",
    "dolphin",
    "org.dolphinemulator.dolphin",
    "org.dolphinemu.dolphin-emu",
    "pcsx2",
    "net.pcsx2.pcsx2",
    "duckstation",
    "org.duckstation.duckstation",
    "ppsspp",
    "org.ppsspp.ppsspp",
];

const RA_SESSION_OWNED_KEYS: &[&str] = &[
    "savestate_auto_save",
    "savestate_auto_load",
    "savestate_directory",
    "sort_savestates_enable",
    "sort_savestates_by_content_enable",
    "savestate_thumbnail_enable",
    "state_slot",
    "network_cmd_enable",
];

static RESUME_SLOT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9_-]{1,32}$").unwrap());
static KEY_UNSAFE_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^A-Za-z0-9._-]+").unwrap());

/// Configurable capture/scan bounds defaulting to the §4.B3 ceilings.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CaptureLimits {
    pub max_state_bytes: u64,
    pub max_candidates: usize,
    pub max_depth: usize,
}

impl Default for CaptureLimits {
    fn default() -> Self {
        Self {
            max_state_bytes: MAX_STATE_FILE_BYTES,
            max_candidates: MAX_SCAN_CANDIDATES,
            max_depth: MAX_SCAN_DEPTH,
        }
    }
}

/// Optional host-probe overrides (used by tests to stay isolated from developer configs).
#[derive(Debug, Clone, Default)]
pub struct ResumeProbeOptions {
    pub retroarch_config_paths: Option<Vec<PathBuf>>,
    pub limits: CaptureLimits,
}

/// Action requested from Quick Resume during launch preparation.
#[derive(Debug, Clone)]
pub enum ResumeRequest {
    /// Clean Play: never auto-load a previous state; arm capture only if enabled & safe.
    CleanPlay,
    /// Explicit Resume of the latest rolling checkpoint.
    Latest {
        expected_capture_id: Option<String>,
        allow_stale: bool,
    },
    /// Explicit Resume of an immutable Moment snapshot, validated independently of rolling state.
    Moment {
        moment_id: String,
        resume_state: Value,
    },
    /// Explicit Resume of a named relative state file inside `state_dir`.
    File {
        relative_path: String,
        expected_capture_id: Option<String>,
        allow_stale: bool,
    },
}

/// Structured refusal error with HTTP status, stable API code, machine reason, and message.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResumeError {
    pub status: u16,
    pub code: &'static str,
    pub reason: &'static str,
    pub message: String,
}

impl ResumeError {
    pub fn new(
        status: u16,
        code: &'static str,
        reason: &'static str,
        message: impl Into<String>,
    ) -> Self {
        Self {
            status,
            code,
            reason,
            message: message.into(),
        }
    }

    pub fn into_api_error(self) -> ApiError {
        ApiError::new(self.status, self.code, self.message)
    }
}

impl std::fmt::Display for ResumeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for ResumeError {}

/// Pre-launch snapshot of one candidate/staged file inside `state_dir`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PreLaunchFileIdentity {
    pub rel_path: String,
    pub size: u64,
    pub mtime_ns: u128,
    pub sha256: String,
}

/// State retained across an active game session by `launch_engine.rs` for post-exit collection.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ArmedResumeLaunch {
    pub game_id: String,
    pub launch_id: String,
    pub adapter_id: String,
    pub emulator_version: String,
    pub effective_core: String,
    pub kind: String,
    pub slot: String,
    pub precedence: String,
    pub state_dir: PathBuf,
    pub expected_output_rel: Option<String>,
    pub expected_globs: Vec<String>,
    pub template: Vec<String>,
    pub capture: Vec<String>,
    pub capture_armed: bool,
    pub is_explicit_resume: bool,
    pub resumed_file: Option<String>,
    pub resumed_capture_id: Option<String>,
    pub started_at_secs: f64,
    pub started_at_ns: u128,
    pub pre_launch_snapshot_taken: bool,
    pub pre_launch_files: Vec<PreLaunchFileIdentity>,
    pub staged_files: Vec<String>,
    pub previous_capture_id: Option<String>,
    pub previous_file: Option<String>,
    pub rom_stem: String,
    pub warnings: Vec<String>,
}

/// Result of arming a resolved `LaunchPlan` before Gamescope or other wrappers run.
#[derive(Debug, Clone)]
pub struct ArmedLaunchResult {
    pub args: Vec<String>,
    pub armed: Option<ArmedResumeLaunch>,
    pub warnings: Vec<String>,
    pub resumed_from_state: bool,
    pub state_file: Option<String>,
    pub capture_id: Option<String>,
}

/// Outcome of post-session state capture (never silently hides skip reasons).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CaptureOutcome {
    pub captured: bool,
    pub reason: String,
    pub meta: Option<Value>,
    pub preserved_previous: bool,
}

impl CaptureOutcome {
    /// Convert to the C2/D recap `checkpoint` outcome schema.
    pub fn to_recap_checkpoint(&self) -> Value {
        if self.captured
            && let Some(meta) = &self.meta
        {
            let cid = meta.get("capture_id").and_then(Value::as_str).unwrap_or("");
            let cat = meta
                .get("captured_at")
                .and_then(Value::as_str)
                .unwrap_or("");
            return json!({
                "status": "saved",
                "job_id": Value::Null,
                "snapshot_id": if cid.is_empty() { Value::Null } else { json!(cid) },
                "capture_id": if cid.is_empty() { Value::Null } else { json!(cid) },
                "reason": "",
                "captured_at": if cat.is_empty() { Value::Null } else { json!(cat) },
                "from_this_launch": true,
                "preserved_previous": self.preserved_previous,
            });
        }
        let status = match self.reason.as_str() {
            "disabled" | "capture-unsupported" => "off",
            "no-new-state" => "no_saves",
            "commit-failed" | "io-error" => "failed",
            _ => "skipped",
        };
        json!({
            "status": status,
            "job_id": Value::Null,
            "snapshot_id": Value::Null,
            "capture_id": Value::Null,
            "reason": self.reason,
            "captured_at": Value::Null,
            "from_this_launch": false,
            "preserved_previous": self.preserved_previous,
        })
    }
}

/// Validated rolling checkpoint ready to load.
#[derive(Debug, Clone)]
pub struct ValidatedResumeTarget {
    pub state_dir: PathBuf,
    pub relative_path: String,
    pub resolved_path: PathBuf,
    pub capture_id: String,
    pub sha256: String,
    pub size: u64,
    pub meta: Map<String, Value>,
    pub stale: bool,
    pub slot_changed: bool,
}

/// Validated immutable Moment snapshot ready to load independently of rolling `state.json`.
#[derive(Debug, Clone)]
pub struct ValidatedMomentTarget {
    pub state_dir: PathBuf,
    pub relative_path: String,
    pub resolved_path: PathBuf,
    pub sha256: String,
    pub size: u64,
    pub machine: Option<String>,
}

// ---------------------------------------------------------------------------
// Basic helpers, slot validation, path containment, and symlink/reparse guards
// ---------------------------------------------------------------------------

pub fn validate_resume_slot(value: Option<&str>) -> Result<String, String> {
    let Some(raw) = value else {
        return Ok(String::new());
    };
    if raw.is_empty() {
        return Ok(String::new());
    }
    if !RESUME_SLOT_RE.is_match(raw) {
        return Err("Resume slot must be 1-32 letters, digits, '-' or '_'.".to_owned());
    }
    Ok(raw.to_owned())
}

pub fn resume_slot_for(game: &Value) -> Result<String, String> {
    let s = validate_resume_slot(game.get("resume_slot").and_then(Value::as_str))?;
    Ok(if s.is_empty() {
        CAPTURE_SLOT.to_owned()
    } else {
        s
    })
}

pub fn resume_state_name_for(game: &Value) -> Result<String, String> {
    let s = validate_resume_slot(game.get("resume_slot").and_then(Value::as_str))?;
    Ok(if s.is_empty() {
        RESUME_SLOT.to_owned()
    } else {
        s
    })
}

pub fn resume_root(data_parent: &Path) -> PathBuf {
    data_parent.join(RESUME_DIRNAME)
}

pub fn state_key(game: &Value) -> String {
    let stable = game
        .get("game_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !stable.is_empty() {
        let mut safe = KEY_UNSAFE_RE.replace_all(stable, "_").into_owned();
        if matches!(safe.as_str(), "" | "." | "..") {
            safe = "game".to_owned();
        }
        if safe != stable || safe.len() > 80 {
            let digest = &hex::encode(Sha1::digest(stable.as_bytes()))[..12];
            let prefix_max = 80 - digest.len() - 1;
            let prefix: String = safe.chars().take(prefix_max).collect();
            return format!("{prefix}-{digest}");
        }
        return safe;
    }
    let name = game.get("name").and_then(Value::as_str).unwrap_or("");
    let path = game.get("path").and_then(Value::as_str).unwrap_or("");
    let input = format!("{name}|{path}");
    hex::encode(Sha1::digest(input.as_bytes()))[..16].to_owned()
}

fn is_symlink_or_reparse(meta: &fs::Metadata) -> bool {
    if meta.file_type().is_symlink() {
        return true;
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return true;
        }
    }
    false
}

fn has_symlink_within(base: &Path, target: &Path) -> bool {
    let Ok(rel) = target.strip_prefix(base) else {
        return true;
    };
    let mut cur = base.to_path_buf();
    if let Ok(meta) = fs::symlink_metadata(&cur)
        && is_symlink_or_reparse(&meta)
    {
        return true;
    }
    for comp in rel.components() {
        match comp {
            Component::Normal(part) => {
                cur.push(part);
                if let Ok(meta) = fs::symlink_metadata(&cur)
                    && is_symlink_or_reparse(&meta)
                {
                    return true;
                }
            }
            _ => return true,
        }
    }
    false
}

pub fn state_dir_for(game: &Value, data_parent: &Path) -> Result<PathBuf, String> {
    let root = resume_root(data_parent);
    if let Ok(meta) = fs::symlink_metadata(&root)
        && is_symlink_or_reparse(&meta)
    {
        return Err("Resume states root must not be a symlink.".to_owned());
    }
    let key = state_key(game);
    let candidate = root.join(&key);
    if let Ok(meta) = fs::symlink_metadata(&candidate)
        && is_symlink_or_reparse(&meta)
    {
        return Err("Resume state directory must not be a symlink.".to_owned());
    }
    let resolved_root = fs::canonicalize(&root).unwrap_or_else(|_| root.clone());
    let resolved = if candidate.exists() {
        fs::canonicalize(&candidate).unwrap_or_else(|_| candidate.clone())
    } else {
        resolved_root.join(&key)
    };
    if resolved == resolved_root || !resolved.starts_with(&resolved_root) {
        return Err("Resume state directory escapes the OpenBox data root.".to_owned());
    }
    Ok(resolved)
}

pub fn safe_state_file(state_dir: &Path, relative: &str) -> Option<PathBuf> {
    let trimmed = relative.trim();
    if trimmed.is_empty() || trimmed.contains('\0') {
        return None;
    }
    let normalized = trimmed.replace('\\', "/");
    let rel = Path::new(&normalized);
    if rel.is_absolute() {
        return None;
    }
    if let Ok(meta) = fs::symlink_metadata(state_dir)
        && is_symlink_or_reparse(&meta)
    {
        return None;
    }
    let mut current = state_dir.to_path_buf();
    for comp in rel.components() {
        match comp {
            Component::Normal(part) => {
                current.push(part);
                let meta = fs::symlink_metadata(&current).ok()?;
                if is_symlink_or_reparse(&meta) {
                    return None;
                }
            }
            _ => return None,
        }
    }
    let resolved_dir = fs::canonicalize(state_dir).ok()?;
    let resolved = fs::canonicalize(&current).ok()?;
    let meta = fs::symlink_metadata(&resolved).ok()?;
    if !resolved.starts_with(&resolved_dir)
        || resolved == resolved_dir
        || is_symlink_or_reparse(&meta)
        || !meta.file_type().is_file()
    {
        return None;
    }
    Some(resolved)
}

fn safe_state_dest(state_dir: &Path, relative: &str) -> Result<PathBuf, String> {
    let trimmed = relative.trim();
    if trimmed.is_empty() || trimmed.contains('\0') {
        return Err("State destination path is empty or invalid.".to_owned());
    }
    let normalized = trimmed.replace('\\', "/");
    let rel = Path::new(&normalized);
    if rel.is_absolute() {
        return Err("State destination path must be relative.".to_owned());
    }
    if let Ok(meta) = fs::symlink_metadata(state_dir)
        && is_symlink_or_reparse(&meta)
    {
        return Err("Refusing to access a symlinked state directory.".to_owned());
    }
    let mut current = state_dir.to_path_buf();
    for comp in rel.components() {
        match comp {
            Component::Normal(part) => {
                current.push(part);
                if let Ok(meta) = fs::symlink_metadata(&current)
                    && is_symlink_or_reparse(&meta)
                {
                    return Err("Refusing to access a symlink inside state directory.".to_owned());
                }
            }
            _ => {
                return Err("State destination path escapes the state directory.".to_owned());
            }
        }
    }
    if current == state_dir {
        return Err("State destination must name a file inside state directory.".to_owned());
    }
    Ok(current)
}

fn safe_single_filename_component(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed == "."
        || trimmed == ".."
        || trimmed.contains('/')
        || trimmed.contains('\\')
        || trimmed.contains('\0')
    {
        return None;
    }
    Some(trimmed.to_owned())
}

fn rom_stem_for(game: &Value) -> Option<String> {
    let path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if path.is_empty() {
        return None;
    }
    let stem = Path::new(path).file_stem()?.to_string_lossy().into_owned();
    safe_single_filename_component(&stem)
}

// ---------------------------------------------------------------------------
// Adapter & safety checks (B1, B2)
// ---------------------------------------------------------------------------

pub fn adapter_state(adapter: Option<&Adapter>) -> StateConfig {
    let Some(a) = adapter else {
        return StateConfig {
            kind: "none".to_owned(),
            ..StateConfig::default()
        };
    };
    let kind = if STATE_KINDS.contains(&a.state.kind.as_str()) {
        a.state.kind.clone()
    } else {
        "none".to_owned()
    };
    StateConfig {
        kind,
        template: a.state.template.clone(),
        capture: a.state.capture.clone(),
        glob: a.state.glob.clone(),
    }
}

pub fn has_auto_capture(state: &StateConfig) -> bool {
    state.kind != "none" && !state.capture.is_empty()
}

fn is_retroarch_adapter(adapter: &Adapter) -> bool {
    adapter.state.kind == "retroarch"
        || adapter
            .adapter_id
            .to_ascii_lowercase()
            .starts_with("retroarch-")
        || adapter
            .emulator_id
            .to_ascii_lowercase()
            .contains("retroarch")
}

fn is_mame_adapter(adapter: &Adapter) -> bool {
    adapter.adapter_id.to_ascii_lowercase().contains("mame")
        || adapter.emulator_id.to_ascii_lowercase().contains("mame")
}

/// Detect unsafe legacy RetroArch templates that pass `-s` / `--save` (SRAM!) in a state block.
///
/// Per ADR 0061, local overrides and old signed packs are never overwritten; instead Quick Resume
/// detects the hazard and refuses unsafe capture/load with a clear explanation.
pub fn detect_unsafe_state_template(adapter: &Adapter) -> Option<String> {
    if !is_retroarch_adapter(adapter) {
        return None;
    }
    for list in [&adapter.state.template, &adapter.state.capture] {
        for (idx, token) in list.iter().enumerate() {
            let trimmed = token.trim();
            if trimmed == "-s" || trimmed == "--save" {
                let next = list.get(idx + 1).map(String::as_str).unwrap_or("");
                if next.is_empty() || next.contains("{state") || trimmed == "-s" {
                    return Some(
                        "Unsafe legacy RetroArch definition: '-s' sets SRAM (battery saves), not save states. Update or roll back the local emulator definition to re-enable Quick Resume."
                            .to_owned(),
                    );
                }
            }
            if trimmed.starts_with("-s=") || trimmed.starts_with("--save=") {
                return Some(
                    "Unsafe legacy RetroArch definition: '-s'/'--save' sets SRAM (battery saves), not save states. Update or roll back the local emulator definition to re-enable Quick Resume."
                        .to_owned(),
                );
            }
        }
    }
    None
}

/// True when RetroAchievements Hardcore mode restricts save-state loading for this adapter/game.
pub fn is_hardcore_restricted(
    game: &Value,
    adapter: Option<&Adapter>,
    settings: &Map<String, Value>,
) -> bool {
    if !settings
        .get("ra_hardcore")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return false;
    }
    if game
        .get("ra_game_id")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
    {
        return true;
    }
    let Some(a) = adapter else {
        return false;
    };
    if is_retroarch_adapter(a) {
        return true;
    }
    let eid = a.emulator_id.trim().to_ascii_lowercase();
    let aid = a.adapter_id.trim().to_ascii_lowercase();
    RA_HARDCORE_EMULATORS
        .iter()
        .any(|k| eid == *k || aid.starts_with(k))
}

fn is_manual_retroarch_slot_name(file_name: &str, rom_stem: &str) -> bool {
    let base = format!("{rom_stem}.state");
    if file_name == base {
        return true;
    }
    if let Some(rest) = file_name.strip_prefix(&base)
        && !rest.is_empty()
        && rest.chars().all(|c| c.is_ascii_digit())
    {
        return true;
    }
    false
}

fn find_manual_slot_in_dir(dir: &Path, rom_stem: &str, max_depth: usize) -> Option<PathBuf> {
    if !dir.is_dir() {
        return None;
    }
    let Ok(rd) = fs::read_dir(dir) else {
        return None;
    };
    for ent in rd.flatten() {
        let path = ent.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            continue;
        };
        if is_symlink_or_reparse(&meta) {
            continue;
        }
        if meta.file_type().is_file() {
            let name = ent.file_name().to_string_lossy().into_owned();
            if is_manual_retroarch_slot_name(&name, rom_stem) {
                return Some(path);
            }
        } else if meta.file_type().is_dir()
            && max_depth > 0
            && let Some(found) = find_manual_slot_in_dir(&path, rom_stem, max_depth - 1)
        {
            return Some(found);
        }
    }
    None
}

fn parse_retroarch_cfg_value(text: &str, key: &str) -> Option<String> {
    let mut result = None;
    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((lhs, rhs)) = line.split_once('=') else {
            continue;
        };
        if lhs.trim() != key {
            continue;
        }
        let val = rhs.trim();
        let unquoted = val
            .strip_prefix('"')
            .and_then(|s| s.strip_suffix('"'))
            .unwrap_or(val)
            .trim();
        result = Some(unquoted.to_owned());
    }
    result
}

fn default_retroarch_config_paths(adapter: &Adapter) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let prefix = detect_adapter_prefix(adapter);
    let is_flatpak = prefix.first().map(String::as_str) == Some("flatpak");
    if let Some(home) = home_dir() {
        if is_flatpak {
            out.push(
                home.join(".var")
                    .join("app")
                    .join("org.libretro.RetroArch")
                    .join("config")
                    .join("retroarch")
                    .join("retroarch.cfg"),
            );
        } else {
            if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME")
                && !xdg.trim().is_empty()
            {
                out.push(PathBuf::from(xdg).join("retroarch").join("retroarch.cfg"));
            }
            out.push(home.join(".config").join("retroarch").join("retroarch.cfg"));
            #[cfg(target_os = "macos")]
            out.push(
                home.join("Library")
                    .join("Application Support")
                    .join("RetroArch")
                    .join("config")
                    .join("retroarch.cfg"),
            );
        }
    }
    #[cfg(windows)]
    if let Ok(appdata) = std::env::var("APPDATA")
        && !appdata.trim().is_empty()
    {
        out.push(
            PathBuf::from(appdata)
                .join("RetroArch")
                .join("retroarch.cfg"),
        );
    }
    out
}

/// Detect whether isolating RetroArch's `savestate_directory` to `state_dir` would hide existing
/// manual RetroArch save slots (`.state`, `.state0`, `.state1`, ...) for `game`.
pub fn detect_retroarch_manual_slots_with_configs(
    game: &Value,
    state_dir: &Path,
    config_paths: &[PathBuf],
) -> Option<PathBuf> {
    let rom_path_str = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if rom_path_str.is_empty() {
        return None;
    }
    let rom_stem = rom_stem_for(game)?;
    let resolved_state_dir =
        fs::canonicalize(state_dir).unwrap_or_else(|_| state_dir.to_path_buf());

    // 1. Manual slots sitting beside the ROM (RetroArch's default when savestate_directory="default").
    if let Some(rom_dir) = Path::new(rom_path_str).parent()
        && rom_dir.is_dir()
    {
        let resolved_rom_dir = fs::canonicalize(rom_dir).unwrap_or_else(|_| rom_dir.to_path_buf());
        if resolved_rom_dir != resolved_state_dir
            && let Some(found) = find_manual_slot_in_dir(&resolved_rom_dir, &rom_stem, 0)
        {
            return Some(found);
        }
    }

    // 2. Manual slots in RetroArch's configured savestate_directory (read-only inspect; never writes).
    for cfg_path in config_paths {
        let Ok(text) = fs::read_to_string(cfg_path) else {
            continue;
        };
        let raw_dir = parse_retroarch_cfg_value(&text, "savestate_directory").unwrap_or_default();
        let candidate_dir = if raw_dir.is_empty() || raw_dir.eq_ignore_ascii_case("default") {
            cfg_path.parent().map(|p| p.join("states"))
        } else if let Some(rest) = raw_dir.strip_prefix("~/") {
            home_dir().map(|h| h.join(rest))
        } else if let Some(rest) = raw_dir.strip_prefix(":/") {
            cfg_path.parent().map(|p| p.join(rest))
        } else {
            Some(PathBuf::from(&raw_dir))
        };
        let Some(dir) = candidate_dir else {
            continue;
        };
        if !dir.is_dir() {
            continue;
        }
        let resolved_dir = fs::canonicalize(&dir).unwrap_or(dir);
        if resolved_dir == resolved_state_dir || resolved_dir.starts_with(&resolved_state_dir) {
            continue;
        }
        let sorted = parse_retroarch_cfg_value(&text, "sort_savestates_enable")
            .is_some_and(|v| v.eq_ignore_ascii_case("true"))
            || parse_retroarch_cfg_value(&text, "sort_savestates_by_content_enable")
                .is_some_and(|v| v.eq_ignore_ascii_case("true"));
        if let Some(found) =
            find_manual_slot_in_dir(&resolved_dir, &rom_stem, if sorted { 1 } else { 0 })
        {
            return Some(found);
        }
    }
    None
}

pub fn detect_retroarch_manual_slots(
    game: &Value,
    state_dir: &Path,
    adapter: &Adapter,
    probe: &ResumeProbeOptions,
) -> Option<PathBuf> {
    if !is_retroarch_adapter(adapter) {
        return None;
    }
    if let Some(ref custom) = probe.retroarch_config_paths {
        return detect_retroarch_manual_slots_with_configs(game, state_dir, custom);
    }
    let defaults = default_retroarch_config_paths(adapter);
    detect_retroarch_manual_slots_with_configs(game, state_dir, &defaults)
}

pub fn adapter_for_launch(
    game: &Value,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
) -> (Option<Adapter>, &'static str) {
    if game
        .get("launch")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
    {
        return (None, "game_launch");
    }
    let adapter_id = game
        .get("emulator_adapter_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let emulator_id = game
        .get("emulator_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    if let Some(a) = find_adapter(adapters, adapter_id, emulator_id)
        && !detect_adapter_prefix(a).is_empty()
    {
        return (Some(apply_core_override(a, game)), "game_adapter");
    }
    let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
    if profiles
        .get(platform)
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
    {
        return (None, "platform_profile");
    }
    if let Some(detected) = detect_adapter_for_platform(adapters, platform) {
        return (
            Some(apply_core_override(detected, game)),
            "registry_adapter",
        );
    }
    (None, "direct_exe")
}

fn flatpak_version(app_id: &str) -> Option<String> {
    let mut cmd = Command::new("flatpak");
    cmd.args(["info", "--show-version", app_id]);
    let out =
        openbox_platform::run_command_timeout(cmd, std::time::Duration::from_secs(5), 64 * 1024)
            .ok()?;
    let ver = String::from_utf8_lossy(&out.stdout).trim().to_owned();
    if ver.is_empty() { None } else { Some(ver) }
}

fn file_stamp(path: &str) -> String {
    if path.is_empty() {
        return String::new();
    }
    match fs::metadata(path) {
        Ok(meta) => {
            let mtime_ns = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            format!("{}:{}:{}", path, mtime_ns, meta.len())
        }
        Err(_) => format!("{path}:unknown"),
    }
}

pub fn emulator_fingerprint(adapter: Option<&Adapter>) -> String {
    let Some(a) = adapter else {
        return "uninstalled".to_owned();
    };
    let prefix = detect_adapter_prefix(a);
    if prefix.is_empty() {
        return "uninstalled".to_owned();
    }
    let core = effective_core_for_adapter(a, &prefix);
    let core_stamp = if core.is_empty() {
        String::new()
    } else if Path::new(&core).is_absolute() {
        format!("|core:{}", file_stamp(&core))
    } else {
        format!("|core:{core}")
    };
    if prefix[0] == "flatpak" {
        let app_id = prefix.last().map(String::as_str).unwrap_or("");
        let ver = flatpak_version(app_id).unwrap_or_else(|| "unknown".to_owned());
        return format!("flatpak:{app_id}:{ver}{core_stamp}");
    }
    format!("{}{}", file_stamp(&prefix[0]), core_stamp)
}

pub fn load_meta(game: &Value, data_parent: &Path) -> Option<Map<String, Value>> {
    let sdir = state_dir_for(game, data_parent).ok()?;
    let path = safe_state_file(&sdir, STATE_META)?;
    let raw = fs::read_to_string(path).ok()?;
    match serde_json::from_str::<Value>(&raw).ok()? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

enum MetaLoadState {
    Absent,
    Valid(Map<String, Value>),
    Corrupt(String),
}

fn load_meta_checked(state_dir: &Path) -> MetaLoadState {
    let meta_path = state_dir.join(STATE_META);
    let Ok(sym_meta) = fs::symlink_metadata(&meta_path) else {
        return MetaLoadState::Absent;
    };
    if is_symlink_or_reparse(&sym_meta) || !sym_meta.file_type().is_file() {
        return MetaLoadState::Corrupt("state.json is not a regular file.".to_owned());
    }
    if sym_meta.len() > 2 * 1024 * 1024 {
        return MetaLoadState::Corrupt("state.json exceeds maximum metadata size.".to_owned());
    }
    let Ok(raw) = fs::read_to_string(&meta_path) else {
        return MetaLoadState::Corrupt("state.json could not be read.".to_owned());
    };
    match serde_json::from_str::<Value>(&raw) {
        Ok(Value::Object(map)) => MetaLoadState::Valid(map),
        _ => MetaLoadState::Corrupt("state.json contains invalid JSON.".to_owned()),
    }
}

pub fn is_stale(meta: Option<&Map<String, Value>>, adapter: &Adapter) -> bool {
    let Some(m) = meta else {
        return false;
    };
    if m.get("adapter_id").and_then(Value::as_str).unwrap_or("") != adapter.adapter_id {
        return true;
    }
    let stored = m
        .get("emulator_version")
        .and_then(Value::as_str)
        .unwrap_or("");
    stored != emulator_fingerprint(Some(adapter))
}

fn is_slot_changed(meta: &Map<String, Value>, game: &Value) -> bool {
    let Some(stored_slot) = meta.get("slot").and_then(Value::as_str) else {
        return false; // Legacy 3.1 state.json did not record slot.
    };
    let current_slot =
        validate_resume_slot(game.get("resume_slot").and_then(Value::as_str)).unwrap_or_default();
    stored_slot != current_slot
}

// ---------------------------------------------------------------------------
// Streaming bounded SHA-256 & atomic staged file copy (B3)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FileIntegrityError {
    NotRegularFile,
    Empty,
    SizeLimitExceeded,
    Incomplete,
    Io(String),
}

fn open_regular_nofollow(path: &Path) -> Result<(File, fs::Metadata), FileIntegrityError> {
    let sym = fs::symlink_metadata(path).map_err(|e| FileIntegrityError::Io(e.to_string()))?;
    if is_symlink_or_reparse(&sym) || !sym.file_type().is_file() {
        return Err(FileIntegrityError::NotRegularFile);
    }
    let mut opts = fs::OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW);
    }
    let file = opts
        .open(path)
        .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
    let meta = file
        .metadata()
        .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
    if !meta.file_type().is_file() {
        return Err(FileIntegrityError::NotRegularFile);
    }
    Ok((file, meta))
}

fn metadata_mtime_ns(meta: &fs::Metadata) -> u128 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

/// Metadata entry describing `rel`: the manifest itself for the current file,
/// the matching `generations` entry for a retained older one, or `None` when
/// this manifest does not describe the file at all.
fn generation_meta<'a>(meta: &'a Map<String, Value>, rel: &str) -> Option<&'a Map<String, Value>> {
    let normalize = |value: Option<&Value>| -> String {
        value
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .replace('\\', "/")
    };
    let target = rel.trim().replace('\\', "/");
    if target.is_empty() {
        return None;
    }
    if normalize(meta.get("file")) == target {
        return Some(meta);
    }
    meta.get("generations")
        .and_then(Value::as_array)
        .and_then(|entries| {
            entries
                .iter()
                .find(|entry| normalize(entry.get("file")) == target)
                .and_then(Value::as_object)
        })
}

/// Stream a regular file in bounded chunks to compute SHA-256 and verify nonempty, size cap,
/// and stability across the read (detecting files truncated or modified mid-read).
pub fn streaming_sha256_bounded(
    path: &Path,
    max_bytes: u64,
) -> Result<(String, u64, u128), FileIntegrityError> {
    let (mut file, before) = open_regular_nofollow(path)?;
    let declared_size = before.len();
    let before_mtime = metadata_mtime_ns(&before);
    if declared_size == 0 {
        return Err(FileIntegrityError::Empty);
    }
    if declared_size > max_bytes {
        return Err(FileIntegrityError::SizeLimitExceeded);
    }
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; STREAM_BUF_SIZE];
    let mut total: u64 = 0;
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
        if n == 0 {
            break;
        }
        total = total.saturating_add(n as u64);
        if total > max_bytes {
            return Err(FileIntegrityError::SizeLimitExceeded);
        }
        hasher.update(&buf[..n]);
    }
    if total == 0 {
        return Err(FileIntegrityError::Empty);
    }
    let after = file
        .metadata()
        .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
    let after_mtime = metadata_mtime_ns(&after);
    if after.len() != total || total != declared_size || after_mtime != before_mtime {
        return Err(FileIntegrityError::Incomplete);
    }
    Ok((hex::encode(hasher.finalize()), total, after_mtime))
}

/// Stream-copy `src` into a new temp file beside `dst`, fsync, chmod 0600, atomically rename
/// into `dst`, and fsync `dst`'s parent directory. Never follows symlinks.
fn atomic_copy_state_file(
    src: &Path,
    dst: &Path,
    max_bytes: u64,
) -> Result<(String, u64, u128), FileIntegrityError> {
    let (mut reader, before) = open_regular_nofollow(src)?;
    let declared_size = before.len();
    let before_mtime = metadata_mtime_ns(&before);
    if declared_size == 0 {
        return Err(FileIntegrityError::Empty);
    }
    if declared_size > max_bytes {
        return Err(FileIntegrityError::SizeLimitExceeded);
    }
    let parent = dst.parent().ok_or_else(|| {
        FileIntegrityError::Io("Destination path has no parent directory.".to_owned())
    })?;
    fs::create_dir_all(parent).map_err(|e| FileIntegrityError::Io(e.to_string()))?;
    if let Ok(pmeta) = fs::symlink_metadata(parent)
        && is_symlink_or_reparse(&pmeta)
    {
        return Err(FileIntegrityError::NotRegularFile);
    }
    if let Ok(dmeta) = fs::symlink_metadata(dst)
        && is_symlink_or_reparse(&dmeta)
    {
        return Err(FileIntegrityError::NotRegularFile);
    }

    let tmp_name = format!(".stage-{}.tmp", &Uuid::new_v4().simple().to_string()[..16]);
    let tmp_path = parent.join(&tmp_name);
    let mut writer = {
        let mut opts = fs::OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        opts.open(&tmp_path)
            .map_err(|e| FileIntegrityError::Io(e.to_string()))?
    };

    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; STREAM_BUF_SIZE];
    let mut total: u64 = 0;
    let copy_res: Result<(), FileIntegrityError> = (|| {
        loop {
            let n = reader
                .read(&mut buf)
                .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
            if n == 0 {
                break;
            }
            total = total.saturating_add(n as u64);
            if total > max_bytes {
                return Err(FileIntegrityError::SizeLimitExceeded);
            }
            hasher.update(&buf[..n]);
            writer
                .write_all(&buf[..n])
                .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
        }
        if total == 0 {
            return Err(FileIntegrityError::Empty);
        }
        let after = reader
            .metadata()
            .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
        if after.len() != total
            || total != declared_size
            || metadata_mtime_ns(&after) != before_mtime
        {
            return Err(FileIntegrityError::Incomplete);
        }
        writer
            .flush()
            .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
        writer
            .sync_all()
            .map_err(|e| FileIntegrityError::Io(e.to_string()))?;
        Ok(())
    })();
    drop(writer);

    if let Err(err) = copy_res {
        let _ = fs::remove_file(&tmp_path);
        return Err(err);
    }

    let _ = set_mode(&tmp_path, 0o600);
    if let Err(err) = fs::rename(&tmp_path, dst) {
        let _ = fs::remove_file(&tmp_path);
        return Err(FileIntegrityError::Io(err.to_string()));
    }
    fsync_directory(parent);
    let dst_mtime = fs::metadata(dst)
        .map(|m| metadata_mtime_ns(&m))
        .unwrap_or(0);
    Ok((hex::encode(hasher.finalize()), total, dst_mtime))
}

// ---------------------------------------------------------------------------
// Bounded glob matcher (B2.2)
// ---------------------------------------------------------------------------

/// Linear/DP wildcard matcher for a single path segment supporting `*` and `?` over Unicode chars.
pub fn match_segment_glob(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti: usize = 0;

    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_pi = Some(pi);
            star_ti = ti;
            pi += 1;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

/// Bounded path glob matcher supporting `*`, `?`, compound suffixes (`*.state*`, `*.s??`),
/// and recursive directory segments (`**/*.sta`).
pub fn match_rel_path_glob(pattern: &str, rel_posix: &str) -> bool {
    let pat_norm = pattern.trim().replace('\\', "/");
    let path_norm = rel_posix.trim().replace('\\', "/");
    if pat_norm.is_empty() || path_norm.is_empty() {
        return false;
    }
    let p_segs: Vec<&str> = pat_norm.split('/').filter(|s| !s.is_empty()).collect();
    let t_segs: Vec<&str> = path_norm.split('/').filter(|s| !s.is_empty()).collect();
    if p_segs.is_empty() || t_segs.is_empty() {
        return false;
    }
    // Dynamic programming over segment indices (no exponential backtracking).
    let (m, n) = (p_segs.len(), t_segs.len());
    let mut dp = vec![vec![false; n + 1]; m + 1];
    dp[0][0] = true;
    for i in 1..=m {
        if p_segs[i - 1] == "**" {
            dp[i][0] = dp[i - 1][0];
        }
    }
    for i in 1..=m {
        for j in 1..=n {
            if p_segs[i - 1] == "**" {
                dp[i][j] = dp[i - 1][j] || dp[i][j - 1];
            } else if dp[i - 1][j - 1] && match_segment_glob(p_segs[i - 1], t_segs[j - 1]) {
                dp[i][j] = true;
            }
        }
    }
    dp[m][n]
}

fn is_excluded_state_filename(name: &str, kind: &str) -> bool {
    if name.is_empty()
        || name == STATE_META
        || name == RA_CONFIG_NAME
        || name.starts_with('.')
        || name.starts_with("thumb.")
    {
        return true;
    }
    let lower = name.to_ascii_lowercase();
    if let Some((_, ext)) = lower.rsplit_once('.') {
        if EXCLUDED_STATE_EXTENSIONS.contains(&ext) {
            return true;
        }
        if kind == "retroarch" && RETROARCH_EXCLUDED_EXTENSIONS.contains(&ext) {
            return true;
        }
    }
    false
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum ScanError {
    DepthLimitExceeded,
    CandidateLimitExceeded,
}

#[derive(Debug, Clone)]
struct ScannedCandidate {
    path: PathBuf,
    rel_posix: String,
    size: u64,
}

fn scan_state_candidates(
    state_dir: &Path,
    kind: &str,
    globs: &[String],
    limits: CaptureLimits,
) -> Result<Vec<ScannedCandidate>, ScanError> {
    if !state_dir.is_dir() {
        return Ok(Vec::new());
    }
    let Ok(resolved_root) = fs::canonicalize(state_dir) else {
        return Ok(Vec::new());
    };
    let patterns: Vec<&str> = if globs.is_empty() {
        vec!["*"]
    } else {
        globs.iter().map(String::as_str).collect()
    };
    struct WalkCtx<'a> {
        resolved_root: &'a Path,
        kind: &'a str,
        patterns: &'a [&'a str],
        limits: CaptureLimits,
        visited_entries: usize,
        seen: HashSet<String>,
        out: Vec<ScannedCandidate>,
    }

    fn walk(
        dir: &Path,
        rel_prefix: &str,
        depth: usize,
        ctx: &mut WalkCtx<'_>,
    ) -> Result<(), ScanError> {
        let Ok(rd) = fs::read_dir(dir) else {
            return Ok(());
        };
        let mut entries: Vec<fs::DirEntry> = rd.flatten().collect();
        entries.sort_by_key(|e| e.file_name());
        for entry in entries {
            let path = entry.path();
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if is_symlink_or_reparse(&meta) {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            if name.starts_with('.') {
                continue;
            }
            let rel_posix = if rel_prefix.is_empty() {
                name.clone()
            } else {
                format!("{rel_prefix}/{name}")
            };

            if meta.file_type().is_dir() {
                if depth == 0
                    && matches!(
                        name.as_str(),
                        ARCHIVE_DIRNAME | MOMENTS_DIRNAME | GENERATIONS_DIRNAME
                    )
                {
                    continue;
                }
                if depth >= ctx.limits.max_depth {
                    return Err(ScanError::DepthLimitExceeded);
                }
                let Ok(resolved_dir) = fs::canonicalize(&path) else {
                    continue;
                };
                if !resolved_dir.starts_with(ctx.resolved_root) {
                    continue;
                }
                walk(&path, &rel_posix, depth + 1, ctx)?;
                continue;
            }

            if !meta.file_type().is_file() {
                continue;
            }
            if is_excluded_state_filename(&name, ctx.kind) {
                continue;
            }
            if !ctx
                .patterns
                .iter()
                .any(|pat| match_rel_path_glob(pat, &rel_posix))
            {
                continue;
            }
            ctx.visited_entries += 1;
            if ctx.visited_entries > ctx.limits.max_candidates {
                return Err(ScanError::CandidateLimitExceeded);
            }
            let Ok(resolved_file) = fs::canonicalize(&path) else {
                continue;
            };
            if !resolved_file.starts_with(ctx.resolved_root) {
                continue;
            }
            if ctx.seen.insert(rel_posix.clone()) {
                ctx.out.push(ScannedCandidate {
                    path: resolved_file,
                    rel_posix,
                    size: meta.len(),
                });
            }
        }
        Ok(())
    }

    let mut ctx = WalkCtx {
        resolved_root: &resolved_root,
        kind,
        patterns: &patterns,
        limits,
        visited_entries: 0,
        seen: HashSet::new(),
        out: Vec::new(),
    };
    walk(state_dir, "", 0, &mut ctx)?;
    Ok(ctx.out)
}

// ---------------------------------------------------------------------------
// RetroArch appendconfig generation & merging with managed settings (B2.1)
// ---------------------------------------------------------------------------

fn extract_existing_appendconfig_paths(argv: &[String]) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut idx = 0;
    while idx < argv.len() {
        let raw_val = if argv[idx] == "--appendconfig" {
            idx += 1;
            argv.get(idx).map(String::as_str)
        } else {
            argv[idx].strip_prefix("--appendconfig=")
        };
        if let Some(val) = raw_val {
            for part in val.split(['|', ',']) {
                let t = part.trim();
                if !t.is_empty() {
                    out.push(PathBuf::from(t));
                }
            }
        }
        idx += 1;
    }
    out
}

fn collect_merged_base_ra_lines(
    argv: &[String],
    state: Option<&Value>,
    platform: &str,
) -> (Vec<String>, Vec<PathBuf>) {
    let mut merged_lines = Vec::new();
    let mut unreadable_paths = Vec::new();
    // RetroArch applies `|`-separated `--appendconfig` files left to right, later files
    // winning, so the merge must let the *last* value of a key win too. Keep the first
    // position of each key for a stable output order but overwrite its value in place.
    let mut key_positions: HashMap<String, usize> = HashMap::new();

    let mut push_filtered = |line: &str| {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            return;
        }
        if let Some((lhs, _)) = trimmed.split_once('=') {
            let key = lhs.trim().to_ascii_lowercase();
            if RA_SESSION_OWNED_KEYS.contains(&key.as_str()) {
                return;
            }
            match key_positions.get(&key) {
                Some(&idx) => merged_lines[idx] = trimmed.to_owned(),
                None => {
                    key_positions.insert(key, merged_lines.len());
                    merged_lines.push(trimmed.to_owned());
                }
            }
        }
    };

    // 1. Existing --appendconfig files already on argv (e.g. managed RetroArch settings).
    for cfg_path in extract_existing_appendconfig_paths(argv) {
        match fs::read_to_string(&cfg_path) {
            Ok(text) => {
                for line in text.lines() {
                    push_filtered(line);
                }
            }
            Err(_) => {
                unreadable_paths.push(cfg_path);
            }
        }
    }

    // 2. Also include managed settings directly from `state` if present (covers callers
    //    that haven't yet passed through resolve_launch's managed settings attachment).
    if let Some(st) = state {
        for line in retroarch_managed_config_lines(st, platform) {
            push_filtered(&line);
        }
    }

    (merged_lines, unreadable_paths)
}

fn write_ra_session_config(
    state_dir: &Path,
    auto_save: bool,
    auto_load: bool,
    base_lines: &[String],
) -> Result<PathBuf, String> {
    fs::create_dir_all(state_dir).map_err(|e| e.to_string())?;
    let target = state_dir.join(RA_CONFIG_NAME);
    if has_symlink_within(state_dir, &target) {
        return Err("Refusing to write a resume config through a symlink.".to_owned());
    }
    let mut lines = Vec::new();
    lines.push(
        "# Auto-generated by OpenBox Quick Resume. Do not edit; rewritten per launch.".to_owned(),
    );
    for l in base_lines {
        lines.push(l.clone());
    }
    lines.push(format!(
        "savestate_auto_save = \"{}\"",
        if auto_save { "true" } else { "false" }
    ));
    lines.push(format!(
        "savestate_auto_load = \"{}\"",
        if auto_load { "true" } else { "false" }
    ));
    lines.push(format!(
        "savestate_directory = \"{}\"",
        state_dir.to_string_lossy()
    ));
    lines.push("savestate_thumbnail_enable = \"true\"".to_owned());
    lines.push("sort_savestates_enable = \"false\"".to_owned());
    lines.push("sort_savestates_by_content_enable = \"false\"".to_owned());
    lines.push("state_slot = \"0\"".to_owned());
    // Never enable network_cmd_enable for file capture.
    let text = lines.join("\n") + "\n";
    atomic_write_text(&target, &text, 0o600).map_err(|e| e.to_string())?;
    Ok(target)
}

fn render_state_args(
    game: &Value,
    raw_args: &[String],
    state_dir: &Path,
    state_path: &str,
    state_name: &str,
    state_config: &str,
) -> Vec<String> {
    let mut ctx = build_context(game, None, "", "");
    ctx.state_path = state_path.to_owned();
    ctx.state_dir = state_dir.to_string_lossy().into_owned();
    ctx.state_name = state_name.to_owned();
    ctx.state_config = state_config.to_owned();
    raw_args.iter().map(|r| substitute_once(r, &ctx)).collect()
}

fn apply_rendered_state_args(
    base_argv: &[String],
    rendered: &[String],
    is_retroarch: bool,
    session_cfg: Option<&Path>,
    unreadable_existing_cfgs: &[PathBuf],
) -> Vec<String> {
    if is_retroarch && let Some(cfg) = session_cfg {
        // Strip --appendconfig <cfg> from rendered so we merge once cleanly in place.
        let mut extra = Vec::new();
        let mut i = 0;
        while i < rendered.len() {
            if rendered[i] == "--appendconfig" {
                i += if i + 1 < rendered.len() { 2 } else { 1 };
                continue;
            }
            if rendered[i].starts_with("--appendconfig=") {
                i += 1;
                continue;
            }
            extra.push(rendered[i].clone());
            i += 1;
        }
        let mut out = if unreadable_existing_cfgs.is_empty() {
            set_single_appendconfig(base_argv, cfg)
        } else {
            let mut parts: Vec<String> = unreadable_existing_cfgs
                .iter()
                .map(|p| p.to_string_lossy().into_owned())
                .collect();
            parts.push(cfg.to_string_lossy().into_owned());
            let joined = PathBuf::from(parts.join("|"));
            set_single_appendconfig(base_argv, &joined)
        };
        out.extend(extra);
        return out;
    }
    let mut out = base_argv.to_vec();
    out.extend(rendered.iter().cloned());
    out
}

/// Remove any scratch staged files created during `arm_resume_launch` when launch aborts
/// before the emulator starts (never deletes `previous_file`, `generations/`, or `moments/`).
pub fn cleanup_aborted_staging(armed: &ArmedResumeLaunch) {
    for staged in &armed.staged_files {
        remove_unreferenced_scratch(&armed.state_dir, staged, armed.previous_file.as_deref());
    }
}

/// Detect whether legacy `extra_args` passed to `start_game_with_extra_args` (such as
/// `moments.rs` calling `inject_resume_args` ahead of launch) already contain pre-armed
/// Quick Resume arguments targeting `<data_dir>/resume_states`.
pub fn is_pre_armed_resume_extra_args(extra_args: &[String], data_dir: &Path) -> bool {
    if extra_args.is_empty() {
        return false;
    }
    let root = data_dir.join(RESUME_DIRNAME);
    let root_str = root.to_string_lossy();
    let root_canon = fs::canonicalize(&root).ok();
    let root_canon_str = root_canon
        .as_ref()
        .map(|p| p.to_string_lossy().into_owned());
    extra_args.iter().any(|arg| {
        if !root_str.is_empty() && arg.contains(root_str.as_ref()) {
            return true;
        }
        if let Some(ref c) = root_canon_str
            && !c.is_empty()
            && arg.contains(c.as_str())
        {
            return true;
        }
        false
    })
}

/// Merge pre-armed `extra_args` (e.g. from `moments.rs`) into `base_args`, preserving any
/// managed RetroArch `--appendconfig` already present on `base_args`.
pub fn merge_pre_armed_extra_args(base_args: &[String], extra_args: &[String]) -> Vec<String> {
    let mut out = base_args.to_vec();
    let mut i = 0;
    while i < extra_args.len() {
        if extra_args[i] == "--appendconfig"
            && let Some(val) = extra_args.get(i + 1)
        {
            out = crate::settings::attach_appendconfig(&out, Path::new(val));
            i += 2;
            continue;
        }
        if let Some(val) = extra_args[i].strip_prefix("--appendconfig=") {
            out = crate::settings::attach_appendconfig(&out, Path::new(val));
            i += 1;
            continue;
        }
        out.push(extra_args[i].clone());
        i += 1;
    }
    out
}

/// Extract only the state-specific extra arguments introduced by `arm_resume_launch` relative to
/// `plan.args`. Used by callers bridging through `start_game_with_extra_args` until `launch_engine`
/// consumes `ArmedLaunchResult::args` directly.
pub fn extra_args_delta(base_args: &[String], armed_args: &[String]) -> Vec<String> {
    if armed_args.len() >= base_args.len() && armed_args[..base_args.len()] == *base_args {
        return armed_args[base_args.len()..].to_vec();
    }
    // RetroArch merges/replaces `--appendconfig <merged_cfg>` in place before the ROM.
    let mut delta = Vec::new();
    let mut idx = 0;
    while idx < armed_args.len() {
        if armed_args[idx] == "--appendconfig"
            && let Some(val) = armed_args.get(idx + 1)
        {
            delta.push("--appendconfig".to_owned());
            delta.push(val.clone());
            idx += 2;
            continue;
        }
        if armed_args[idx].starts_with("--appendconfig=") {
            delta.push(armed_args[idx].clone());
        }
        idx += 1;
    }
    delta
}

// ---------------------------------------------------------------------------
// Validation helpers (B4): rolling state & Moment state
// ---------------------------------------------------------------------------

/// Validate a rolling resume checkpoint on disk (regular file, bounds, size, SHA-256, game_id,
/// expected_capture_id, slot drift, adapter/core/version staleness).
#[allow(clippy::too_many_arguments)]
pub fn validate_resume_action(
    game: &Value,
    adapter: &Adapter,
    settings: &Map<String, Value>,
    data_parent: &Path,
    relative_override: Option<&str>,
    expected_capture_id: Option<&str>,
    allow_stale: bool,
    limits: CaptureLimits,
) -> Result<ValidatedResumeTarget, ResumeError> {
    if !settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
    {
        return Err(ResumeError::new(
            400,
            "QUICK_RESUME_DISABLED",
            "disabled",
            "Quick Resume is disabled in Settings.",
        ));
    }
    let path_str = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let shelf = game.get("shelf").and_then(Value::as_bool).unwrap_or(false);
    let manual = game
        .get("manual_entry")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if shelf || manual || path_str.is_empty() || !Path::new(path_str).exists() {
        return Err(ResumeError::new(
            400,
            "RESUME_PATH_MISSING",
            "missing-path",
            "The game file or drive is currently unavailable.",
        ));
    }
    if let Some(reason) = detect_unsafe_state_template(adapter) {
        return Err(ResumeError::new(
            400,
            "RESUME_UNSAFE_TEMPLATE",
            "unsafe-legacy-template",
            reason,
        ));
    }
    let state = adapter_state(Some(adapter));
    if state.kind == "none" {
        return Err(ResumeError::new(
            400,
            "RESUME_UNSUPPORTED",
            "unsupported-adapter",
            "This launch path cannot resume from a saved state.",
        ));
    }
    if is_hardcore_restricted(game, Some(adapter), settings) {
        return Err(ResumeError::new(
            409,
            "RESUME_HARDCORE_RESTRICTED",
            "ra-hardcore-restricted",
            "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
        ));
    }
    let sdir = state_dir_for(game, data_parent)
        .map_err(|e| ResumeError::new(400, "RESUME_STATE_INVALID", "invalid-state-dir", e))?;
    let meta = match load_meta_checked(&sdir) {
        MetaLoadState::Absent => {
            return Err(ResumeError::new(
                404,
                "RESUME_STATE_MISSING",
                "missing-state",
                "No captured state exists for this game.",
            ));
        }
        MetaLoadState::Corrupt(detail) => {
            return Err(ResumeError::new(
                409,
                "RESUME_STATE_CORRUPT",
                "corrupt-state",
                format!("Stored Quick Resume metadata is corrupt: {detail}"),
            ));
        }
        MetaLoadState::Valid(m) => m,
    };

    // Game identity check (if stamped on state.json).
    let game_id = game
        .get("game_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if let Some(meta_gid) = meta
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && !game_id.is_empty()
        && meta_gid != game_id
    {
        return Err(ResumeError::new(
            409,
            "RESUME_STATE_CORRUPT",
            "game-id-mismatch",
            "The stored state metadata belongs to a different game.",
        ));
    }

    let current_capture_id = meta
        .get("capture_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    if let Some(expected) = expected_capture_id.map(str::trim).filter(|s| !s.is_empty())
        && expected != current_capture_id
    {
        return Err(ResumeError::new(
            409,
            "RESUME_CAPTURE_CHANGED",
            "capture-changed",
            format!(
                "The stored checkpoint changed before launch (expected {expected}, current {}).",
                if current_capture_id.is_empty() {
                    "none"
                } else {
                    &current_capture_id
                }
            ),
        ));
    }

    let rel = match relative_override
        .map(str::trim)
        .filter(|s| !s.is_empty() && *s != "latest")
    {
        Some(r) => r.to_owned(),
        None => meta
            .get("file")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned(),
    };
    if rel.is_empty() {
        return Err(ResumeError::new(
            409,
            "RESUME_STATE_CORRUPT",
            "corrupt-state",
            "The stored Quick Resume metadata does not reference a state file.",
        ));
    }
    let resolved = safe_state_file(&sdir, &rel).ok_or_else(|| {
        ResumeError::new(
            404,
            "RESUME_STATE_MISSING",
            "missing-state",
            "The captured state file is missing.",
        )
    })?;

    let (actual_sha256, actual_size, _) =
        streaming_sha256_bounded(&resolved, limits.max_state_bytes).map_err(|err| match err {
            FileIntegrityError::SizeLimitExceeded => ResumeError::new(
                409,
                "RESUME_STATE_CORRUPT",
                "size-limit-exceeded",
                "The captured state file exceeds the maximum allowed size.",
            ),
            FileIntegrityError::Empty => ResumeError::new(
                409,
                "RESUME_STATE_CORRUPT",
                "corrupt-state",
                "The captured state file is empty.",
            ),
            FileIntegrityError::NotRegularFile => ResumeError::new(
                409,
                "RESUME_STATE_CORRUPT",
                "corrupt-state",
                "The captured state file is not a regular file.",
            ),
            FileIntegrityError::Incomplete | FileIntegrityError::Io(_) => ResumeError::new(
                409,
                "RESUME_STATE_CORRUPT",
                "corrupt-state",
                "The captured state file could not be verified.",
            ),
        })?;

    // The top-level size/sha256 describe `meta["file"]` only.  A caller asking
    // for an older generation (`ResumeRequest::File` / a stale file name) must
    // be checked against that generation's own hash, or every such request
    // failed with a bogus 409 RESUME_STATE_CORRUPT (PP-203).
    let expected = generation_meta(&meta, &rel);
    if let Some(expected_size) = expected.and_then(|e| e.get("size")).and_then(Value::as_u64)
        && expected_size > 0
        && actual_size != expected_size
    {
        return Err(ResumeError::new(
            409,
            "RESUME_STATE_CORRUPT",
            "corrupt-state",
            "The captured state file size no longer matches its recorded metadata.",
        ));
    }
    if let Some(expected_sha) = expected
        .and_then(|e| e.get("sha256"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && !actual_sha256.eq_ignore_ascii_case(expected_sha)
    {
        return Err(ResumeError::new(
            409,
            "RESUME_STATE_CORRUPT",
            "corrupt-state",
            "The captured state file failed integrity verification (checksum mismatch).",
        ));
    }

    let slot_changed = is_slot_changed(&meta, game);
    let stale = is_stale(Some(&meta), adapter) || slot_changed;
    if stale && !allow_stale {
        let msg = if slot_changed {
            "The stored state belongs to a different resume slot. Start clean, or switch back to that slot."
        } else {
            "The stored state was captured by a different adapter, core, or emulator build. Start clean, or pass allow_stale to load it anyway."
        };
        return Err(ResumeError::new(
            409,
            "RESUME_STATE_STALE",
            if slot_changed {
                "slot-changed"
            } else {
                "stale-state"
            },
            msg,
        ));
    }

    Ok(ValidatedResumeTarget {
        state_dir: sdir,
        relative_path: rel.replace('\\', "/"),
        resolved_path: resolved,
        capture_id: current_capture_id,
        sha256: actual_sha256,
        size: actual_size,
        meta,
        stale,
        slot_changed,
    })
}

/// Validate a Moment's own immutable `resume_state` metadata and snapshot file independently of
/// whether rolling `state.json` still exists (Work Package B4).
pub fn validate_moment_resume_target(
    game: &Value,
    adapter: &Adapter,
    settings: &Map<String, Value>,
    resume_state: &Value,
    data_parent: &Path,
    limits: CaptureLimits,
) -> Result<ValidatedMomentTarget, ResumeError> {
    if !settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
    {
        return Err(ResumeError::new(
            400,
            "QUICK_RESUME_DISABLED",
            "disabled",
            "Quick Resume is disabled in Settings.",
        ));
    }
    let path_str = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let shelf = game.get("shelf").and_then(Value::as_bool).unwrap_or(false);
    let manual = game
        .get("manual_entry")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if shelf || manual || path_str.is_empty() || !Path::new(path_str).exists() {
        return Err(ResumeError::new(
            400,
            "RESUME_PATH_MISSING",
            "missing-path",
            "The game file or drive is currently unavailable.",
        ));
    }
    if let Some(reason) = detect_unsafe_state_template(adapter) {
        return Err(ResumeError::new(
            400,
            "RESUME_UNSAFE_TEMPLATE",
            "unsafe-legacy-template",
            reason,
        ));
    }
    let state = adapter_state(Some(adapter));
    if state.kind == "none" {
        return Err(ResumeError::new(
            400,
            "RESUME_UNSUPPORTED",
            "unsupported-adapter",
            "This launch path cannot resume from a saved state.",
        ));
    }
    if is_hardcore_restricted(game, Some(adapter), settings) {
        return Err(ResumeError::new(
            409,
            "RESUME_HARDCORE_RESTRICTED",
            "ra-hardcore-restricted",
            "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
        ));
    }
    let Some(obj) = resume_state.as_object() else {
        return Err(ResumeError::new(
            404,
            "MOMENT_RESUME_MISSING",
            "missing-moment-snapshot",
            "This moment has no immutable resume snapshot.",
        ));
    };
    if obj.get("immutable") != Some(&Value::Bool(true)) {
        return Err(ResumeError::new(
            404,
            "MOMENT_RESUME_MISSING",
            "missing-moment-snapshot",
            "This moment has no immutable resume snapshot.",
        ));
    }
    let rel = obj
        .get("file")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .replace('\\', "/");
    if rel.is_empty() || !rel.starts_with("moments/") {
        return Err(ResumeError::new(
            400,
            "MOMENT_RESUME_INVALID",
            "invalid-moment-snapshot",
            "Moment resume reference is invalid.",
        ));
    }
    if obj.get("adapter_id").and_then(Value::as_str).unwrap_or("") != adapter.adapter_id {
        return Err(ResumeError::new(
            409,
            "MOMENT_RESUME_STALE",
            "stale-moment",
            "The moment was captured by a different adapter.",
        ));
    }
    if obj
        .get("emulator_version")
        .and_then(Value::as_str)
        .unwrap_or("")
        != emulator_fingerprint(Some(adapter))
    {
        return Err(ResumeError::new(
            409,
            "MOMENT_RESUME_STALE",
            "stale-moment",
            "The moment was captured by a different emulator build or core.",
        ));
    }
    let sdir = state_dir_for(game, data_parent)
        .map_err(|e| ResumeError::new(400, "MOMENT_RESUME_INVALID", "invalid-state-dir", e))?;
    let resolved = safe_state_file(&sdir, &rel).ok_or_else(|| {
        ResumeError::new(
            404,
            "MOMENT_RESUME_MISSING",
            "missing-moment-snapshot",
            "This moment's resume snapshot is missing.",
        )
    })?;
    let (actual_sha, actual_size, _) = streaming_sha256_bounded(&resolved, limits.max_state_bytes)
        .map_err(|err| match err {
            FileIntegrityError::SizeLimitExceeded => ResumeError::new(
                400,
                "MOMENT_RESUME_INVALID",
                "size-limit-exceeded",
                "Moment resume snapshot exceeds maximum allowed size.",
            ),
            _ => ResumeError::new(
                400,
                "MOMENT_RESUME_INVALID",
                "corrupt-moment-snapshot",
                "Moment resume snapshot failed its integrity check.",
            ),
        })?;
    if let Some(expected_size) = obj.get("size").and_then(Value::as_u64)
        && expected_size > 0
        && actual_size != expected_size
    {
        return Err(ResumeError::new(
            400,
            "MOMENT_RESUME_INVALID",
            "corrupt-moment-snapshot",
            "Moment resume snapshot size failed its integrity check.",
        ));
    }
    if let Some(expected_sha) = obj
        .get("sha256")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && !actual_sha.eq_ignore_ascii_case(expected_sha)
    {
        return Err(ResumeError::new(
            400,
            "MOMENT_RESUME_INVALID",
            "corrupt-moment-snapshot",
            "Moment resume snapshot failed its integrity check.",
        ));
    }
    let machine = obj
        .get("machine")
        .and_then(Value::as_str)
        .and_then(safe_single_filename_component);
    Ok(ValidatedMomentTarget {
        state_dir: sdir,
        relative_path: rel,
        resolved_path: resolved,
        sha256: actual_sha,
        size: actual_size,
        machine,
    })
}

// ---------------------------------------------------------------------------
// Staging helpers (RetroArch .state.auto & MAME <machine>/<slot>.sta)
// ---------------------------------------------------------------------------

fn retroarch_auto_state_rel(game: &Value) -> Option<String> {
    let stem = rom_stem_for(game)?;
    Some(format!("{stem}.state.auto"))
}

fn mame_machine_for(
    game: &Value,
    meta_machine: Option<&str>,
    target_rel: Option<&str>,
) -> Option<String> {
    if let Some(m) = meta_machine.and_then(safe_single_filename_component) {
        return Some(m);
    }
    if let Some(rel) = target_rel {
        let norm = rel.replace('\\', "/");
        if let Some((first, _)) = norm.split_once('/')
            && !matches!(
                first,
                ARCHIVE_DIRNAME | MOMENTS_DIRNAME | GENERATIONS_DIRNAME
            )
            && let Some(m) = safe_single_filename_component(first)
        {
            return Some(m);
        }
    }
    rom_stem_for(game)
}

fn remove_unreferenced_scratch(state_dir: &Path, rel: &str, active_file: Option<&str>) {
    let norm_rel = rel.replace('\\', "/");
    if active_file.is_some_and(|a| a.replace('\\', "/") == norm_rel) {
        return;
    }
    if norm_rel.starts_with("moments/") || norm_rel.starts_with("generations/") {
        return;
    }
    let Ok(dest) = safe_state_dest(state_dir, &norm_rel) else {
        return;
    };
    if let Ok(meta) = fs::symlink_metadata(&dest)
        && !is_symlink_or_reparse(&meta)
        && meta.file_type().is_file()
    {
        let _ = fs::remove_file(&dest);
    }
}

fn snapshot_pre_launch_files(
    state_dir: &Path,
    kind: &str,
    globs: &[String],
    limits: CaptureLimits,
) -> Vec<PreLaunchFileIdentity> {
    let Ok(cands) = scan_state_candidates(state_dir, kind, globs, limits) else {
        return Vec::new();
    };
    let mut out = Vec::with_capacity(cands.len());
    for cand in cands {
        if let Ok((sha, size, mtime_ns)) =
            streaming_sha256_bounded(&cand.path, limits.max_state_bytes)
        {
            out.push(PreLaunchFileIdentity {
                rel_path: cand.rel_posix,
                size,
                mtime_ns,
                sha256: sha,
            });
        }
    }
    out
}

fn now_epoch_secs_and_ns() -> (f64, u128) {
    let dur = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    (dur.as_secs_f64(), dur.as_nanos())
}

// ---------------------------------------------------------------------------
// Primary B1/B2/B4 entry point: arm_resume_launch (from resolved LaunchPlan)
// ---------------------------------------------------------------------------

/// Arm Quick Resume capture or explicit state loading directly from the resolved `LaunchPlan`.
///
/// Always call this ONCE on `plan` BEFORE `gamescope::wrap_launch_command` or other wrappers.
/// Never rediscovers an adapter independently after a custom command or profile won.
#[allow(clippy::too_many_arguments)]
pub fn arm_resume_launch(
    plan: &LaunchPlan,
    game: &Value,
    settings: &Map<String, Value>,
    state_root_opt: Option<&Value>,
    data_parent: &Path,
    launch_id: &str,
    request: ResumeRequest,
) -> Result<ArmedLaunchResult, ResumeError> {
    arm_resume_launch_with_options(
        plan,
        game,
        settings,
        state_root_opt,
        data_parent,
        launch_id,
        request,
        &ResumeProbeOptions::default(),
    )
}

#[allow(clippy::too_many_arguments)]
pub fn arm_resume_launch_with_options(
    plan: &LaunchPlan,
    game: &Value,
    settings: &Map<String, Value>,
    state_root_opt: Option<&Value>,
    data_parent: &Path,
    launch_id: &str,
    request: ResumeRequest,
    probe: &ResumeProbeOptions,
) -> Result<ArmedLaunchResult, ResumeError> {
    let is_explicit = !matches!(request, ResumeRequest::CleanPlay);
    let enabled = settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    if !enabled {
        if is_explicit {
            return Err(ResumeError::new(
                400,
                "QUICK_RESUME_DISABLED",
                "disabled",
                "Quick Resume is disabled in Settings.",
            ));
        }
        return Ok(ArmedLaunchResult {
            args: plan.args.clone(),
            armed: None,
            warnings: Vec::new(),
            resumed_from_state: false,
            state_file: None,
            capture_id: None,
        });
    }

    // Validate game slot before launching (even on clean Play).
    let raw_slot = validate_resume_slot(game.get("resume_slot").and_then(Value::as_str))
        .map_err(|err| ResumeError::new(400, "RESUME_SLOT_INVALID", "invalid-slot", err))?;

    let Some(ref adapter) = plan.adapter else {
        if is_explicit {
            let reason = if matches!(plan.precedence, "game_launch" | "platform_profile") {
                "custom-launch"
            } else {
                "unsupported-adapter"
            };
            return Err(ResumeError::new(
                400,
                "RESUME_UNSUPPORTED",
                reason,
                "This launch path cannot resume from a saved state.",
            ));
        }
        return Ok(ArmedLaunchResult {
            args: plan.args.clone(),
            armed: None,
            warnings: Vec::new(),
            resumed_from_state: false,
            state_file: None,
            capture_id: None,
        });
    };

    let state_cfg = adapter_state(Some(adapter));
    if state_cfg.kind == "none" {
        if is_explicit {
            return Err(ResumeError::new(
                400,
                "RESUME_UNSUPPORTED",
                "unsupported-adapter",
                "This launch path cannot resume from a saved state.",
            ));
        }
        return Ok(ArmedLaunchResult {
            args: plan.args.clone(),
            armed: None,
            warnings: Vec::new(),
            resumed_from_state: false,
            state_file: None,
            capture_id: None,
        });
    }

    // Detect unsafe legacy -s {state_path} templates even when a user override or old signed pack
    // shadows the bundled definition (ADR 0061: never overwrite the local file).
    if let Some(unsafe_msg) = detect_unsafe_state_template(adapter) {
        if is_explicit {
            return Err(ResumeError::new(
                400,
                "RESUME_UNSAFE_TEMPLATE",
                "unsafe-legacy-template",
                unsafe_msg,
            ));
        }
        return Ok(ArmedLaunchResult {
            args: plan.args.clone(),
            armed: None,
            warnings: vec![unsafe_msg],
            resumed_from_state: false,
            state_file: None,
            capture_id: None,
        });
    }

    // RetroAchievements Hardcore mode restriction.
    if is_hardcore_restricted(game, Some(adapter), settings) {
        if is_explicit {
            return Err(ResumeError::new(
                409,
                "RESUME_HARDCORE_RESTRICTED",
                "ra-hardcore-restricted",
                "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
            ));
        }
        return Ok(ArmedLaunchResult {
            args: plan.args.clone(),
            armed: None,
            warnings: vec![
                "Quick Resume capture is paused while RetroAchievements Hardcore mode is enabled."
                    .to_owned(),
            ],
            resumed_from_state: false,
            state_file: None,
            capture_id: None,
        });
    }

    let sdir = state_dir_for(game, data_parent)
        .map_err(|e| ResumeError::new(400, "RESUME_STATE_INVALID", "invalid-state-dir", e))?;
    let existing_meta = load_meta(game, data_parent);
    let previous_file = existing_meta
        .as_ref()
        .and_then(|m| m.get("file"))
        .and_then(Value::as_str)
        .map(str::to_owned);
    let previous_capture_id = existing_meta
        .as_ref()
        .and_then(|m| m.get("capture_id"))
        .and_then(Value::as_str)
        .map(str::to_owned);
    let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
    let rom_stem = rom_stem_for(game).unwrap_or_default();
    let ra_adapter = is_retroarch_adapter(adapter);
    let mame_adapter = is_mame_adapter(adapter);
    let mut warnings = Vec::new();

    match request {
        ResumeRequest::CleanPlay => {
            // Empty `capture` template means NOT auto-capture support.
            if !has_auto_capture(&state_cfg) {
                return Ok(ArmedLaunchResult {
                    args: plan.args.clone(),
                    armed: None,
                    warnings,
                    resumed_from_state: false,
                    state_file: None,
                    capture_id: None,
                });
            }
            // RetroArch manual-slot isolation check: if redirecting savestate_directory would
            // hide existing manual slots, leave capture off and explain why.
            if ra_adapter
                && let Some(slot_path) = detect_retroarch_manual_slots(game, &sdir, adapter, probe)
            {
                warnings.push(format!(
                    "Quick Resume automatic capture was left off for this game because existing RetroArch manual save slots were found at {} and isolating savestate_directory would hide them.",
                    slot_path.display()
                ));
                return Ok(ArmedLaunchResult {
                    args: plan.args.clone(),
                    armed: None,
                    warnings,
                    resumed_from_state: false,
                    state_file: None,
                    capture_id: None,
                });
            }

            // Prepare clean scratch area without touching any committed generation or Moment.
            let mut expected_output_rel = None;
            if ra_adapter && let Some(auto_rel) = retroarch_auto_state_rel(game) {
                remove_unreferenced_scratch(&sdir, &auto_rel, previous_file.as_deref());
                expected_output_rel = Some(auto_rel);
            } else if mame_adapter && let Some(machine) = mame_machine_for(game, None, None) {
                let auto_rel = format!("{machine}/auto.sta");
                remove_unreferenced_scratch(&sdir, &auto_rel, previous_file.as_deref());
                // MAME `-autosave` both saves on exit AND auto-loads `<machine>/auto.sta` on start.
                // If `<machine>/auto.sta` still exists (e.g. a legacy pre-3.2 `state.json` directly
                // references it instead of `generations/`), leave `-autosave` off on Clean Play so
                // clean boot never silently auto-loads an old state.
                if safe_state_file(&sdir, &auto_rel).is_some() {
                    warnings.push(
                        "Quick Resume capture was left off on Clean Play because an active MAME auto.sta is still present and -autosave would auto-load it.".to_owned(),
                    );
                    return Ok(ArmedLaunchResult {
                        args: plan.args.clone(),
                        armed: None,
                        warnings,
                        resumed_from_state: false,
                        state_file: None,
                        capture_id: None,
                    });
                }
                expected_output_rel = Some(auto_rel);
            }

            let needs_cfg = state_cfg
                .capture
                .iter()
                .any(|s| s.contains("{state_config}"));
            let (base_lines, unreadable_cfgs) = if ra_adapter && needs_cfg {
                collect_merged_base_ra_lines(&plan.args, state_root_opt, platform)
            } else {
                (Vec::new(), Vec::new())
            };
            let session_cfg = if needs_cfg {
                match write_ra_session_config(&sdir, true, false, &base_lines) {
                    Ok(p) => Some(p),
                    Err(err) => {
                        warnings.push(format!(
                            "Could not arm Quick Resume capture (config write failed): {err}"
                        ));
                        return Ok(ArmedLaunchResult {
                            args: plan.args.clone(),
                            armed: None,
                            warnings,
                            resumed_from_state: false,
                            state_file: None,
                            capture_id: None,
                        });
                    }
                }
            } else {
                None
            };
            let cfg_str = session_cfg
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned())
                .unwrap_or_default();
            let slot_arg = if raw_slot.is_empty() {
                CAPTURE_SLOT.to_owned()
            } else {
                raw_slot.clone()
            };
            let rendered =
                render_state_args(game, &state_cfg.capture, &sdir, "", &slot_arg, &cfg_str);
            let final_args = apply_rendered_state_args(
                &plan.args,
                &rendered,
                ra_adapter,
                session_cfg.as_deref(),
                &unreadable_cfgs,
            );
            let pre_launch_files =
                snapshot_pre_launch_files(&sdir, &state_cfg.kind, &state_cfg.glob, probe.limits);
            let (started_at_secs, started_at_ns) = now_epoch_secs_and_ns();
            let armed = ArmedResumeLaunch {
                game_id: game
                    .get("game_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
                launch_id: launch_id.to_owned(),
                adapter_id: adapter.adapter_id.clone(),
                emulator_version: emulator_fingerprint(Some(adapter)),
                effective_core: plan.effective_core.clone(),
                kind: state_cfg.kind.clone(),
                slot: raw_slot,
                precedence: plan.precedence.to_owned(),
                state_dir: sdir,
                expected_output_rel,
                expected_globs: state_cfg.glob.clone(),
                template: state_cfg.template.clone(),
                capture: state_cfg.capture.clone(),
                capture_armed: true,
                is_explicit_resume: false,
                resumed_file: None,
                resumed_capture_id: None,
                started_at_secs,
                started_at_ns,
                pre_launch_snapshot_taken: true,
                pre_launch_files,
                staged_files: Vec::new(),
                previous_capture_id,
                previous_file,
                rom_stem,
                warnings: warnings.clone(),
            };
            Ok(ArmedLaunchResult {
                args: final_args,
                armed: Some(armed),
                warnings,
                resumed_from_state: false,
                state_file: None,
                capture_id: None,
            })
        }
        ResumeRequest::Latest {
            ref expected_capture_id,
            allow_stale,
        }
        | ResumeRequest::File {
            relative_path: _,
            ref expected_capture_id,
            allow_stale,
        } => {
            let rel_override = match &request {
                ResumeRequest::File { relative_path, .. } => Some(relative_path.as_str()),
                _ => None,
            };
            let validated = validate_resume_action(
                game,
                adapter,
                settings,
                data_parent,
                rel_override,
                expected_capture_id.as_deref(),
                allow_stale,
                probe.limits,
            )?;
            let meta_machine = validated
                .meta
                .get("machine")
                .and_then(Value::as_str)
                .map(str::to_owned);
            arm_explicit_load(
                plan,
                adapter,
                &state_cfg,
                game,
                state_root_opt,
                &validated.state_dir,
                &validated.relative_path,
                &validated.resolved_path,
                Some(validated.capture_id),
                meta_machine.as_deref(),
                raw_slot,
                launch_id,
                previous_capture_id,
                previous_file,
                rom_stem,
                probe,
            )
        }
        ResumeRequest::Moment {
            moment_id: _,
            resume_state,
        } => {
            let validated = validate_moment_resume_target(
                game,
                adapter,
                settings,
                &resume_state,
                data_parent,
                probe.limits,
            )?;
            arm_explicit_load(
                plan,
                adapter,
                &state_cfg,
                game,
                state_root_opt,
                &validated.state_dir,
                &validated.relative_path,
                &validated.resolved_path,
                None,
                validated.machine.as_deref(),
                raw_slot,
                launch_id,
                previous_capture_id,
                previous_file,
                rom_stem,
                probe,
            )
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn arm_explicit_load(
    plan: &LaunchPlan,
    adapter: &Adapter,
    state_cfg: &StateConfig,
    game: &Value,
    state_root_opt: Option<&Value>,
    sdir: &Path,
    target_rel: &str,
    target_resolved: &Path,
    resumed_capture_id: Option<String>,
    meta_machine: Option<&str>,
    raw_slot: String,
    launch_id: &str,
    previous_capture_id: Option<String>,
    previous_file: Option<String>,
    rom_stem: String,
    probe: &ResumeProbeOptions,
) -> Result<ArmedLaunchResult, ResumeError> {
    let ra_adapter = is_retroarch_adapter(adapter);
    let mame_adapter = is_mame_adapter(adapter);
    let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
    let state_name = if raw_slot.is_empty() {
        RESUME_SLOT.to_owned()
    } else {
        raw_slot.clone()
    };

    let mut staged_files = Vec::new();
    let mut expected_output_rel = None;
    let mut warnings = Vec::new();
    let mut capture_rearm = has_auto_capture(state_cfg);

    if ra_adapter {
        let auto_rel = retroarch_auto_state_rel(game).ok_or_else(|| {
            ResumeError::new(
                400,
                "RESUME_PATH_MISSING",
                "missing-path",
                "Could not determine RetroArch auto-state filename for this game.",
            )
        })?;
        let auto_dest = safe_state_dest(sdir, &auto_rel)
            .map_err(|e| ResumeError::new(400, "RESUME_STATE_INVALID", "invalid-state-path", e))?;
        // Stage a copy of the validated target state into `<state_dir>/<rom_stem>.state.auto`
        // without mutating the source generation or immutable Moment!
        if fs::canonicalize(&auto_dest).ok().as_deref() != Some(target_resolved) {
            atomic_copy_state_file(target_resolved, &auto_dest, probe.limits.max_state_bytes)
                .map_err(|e| {
                    ResumeError::new(
                        500,
                        "RESUME_STAGE_FAILED",
                        "stage-failed",
                        format!("Could not stage RetroArch resume state: {e:?}"),
                    )
                })?;
        }
        staged_files.push(auto_rel.clone());
        expected_output_rel = Some(auto_rel);
        if let Some(slot_path) = detect_retroarch_manual_slots(game, sdir, adapter, probe) {
            capture_rearm = false;
            warnings.push(format!(
                "Loaded explicit checkpoint, but auto-save on exit was left off because manual RetroArch save slots exist at {}.",
                slot_path.display()
            ));
        }
    } else if mame_adapter {
        let machine = mame_machine_for(game, meta_machine, Some(target_rel)).ok_or_else(|| {
            ResumeError::new(
                400,
                "RESUME_STATE_INVALID",
                "invalid-machine",
                "Could not determine MAME machine name for this game.",
            )
        })?;
        let stage_rel = format!("{machine}/{state_name}.sta");
        let stage_dest = safe_state_dest(sdir, &stage_rel)
            .map_err(|e| ResumeError::new(400, "RESUME_STATE_INVALID", "invalid-state-path", e))?;
        if fs::canonicalize(&stage_dest).ok().as_deref() != Some(target_resolved) {
            atomic_copy_state_file(target_resolved, &stage_dest, probe.limits.max_state_bytes)
                .map_err(|e| {
                    ResumeError::new(
                        500,
                        "RESUME_STAGE_FAILED",
                        "stage-failed",
                        format!("Could not stage MAME resume slot: {e:?}"),
                    )
                })?;
        }
        staged_files.push(stage_rel);
        let auto_rel = format!("{machine}/auto.sta");
        remove_unreferenced_scratch(sdir, &auto_rel, previous_file.as_deref());
        expected_output_rel = Some(auto_rel);
    }

    let needs_cfg = state_cfg
        .template
        .iter()
        .any(|s| s.contains("{state_config}"));
    let (base_lines, unreadable_cfgs) = if ra_adapter && needs_cfg {
        collect_merged_base_ra_lines(&plan.args, state_root_opt, platform)
    } else {
        (Vec::new(), Vec::new())
    };
    let session_cfg = if needs_cfg {
        let cfg_path =
            write_ra_session_config(sdir, capture_rearm, true, &base_lines).map_err(|err| {
                ResumeError::new(
                    500,
                    "RESUME_CONFIG_FAILED",
                    "config-write-failed",
                    format!("Could not write RetroArch resume config: {err}"),
                )
            })?;
        Some(cfg_path)
    } else {
        None
    };
    let cfg_str = session_cfg
        .as_ref()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default();
    let rendered = render_state_args(
        game,
        &state_cfg.template,
        sdir,
        &target_resolved.to_string_lossy(),
        &state_name,
        &cfg_str,
    );
    let final_args = apply_rendered_state_args(
        &plan.args,
        &rendered,
        ra_adapter,
        session_cfg.as_deref(),
        &unreadable_cfgs,
    );
    let pre_launch_files =
        snapshot_pre_launch_files(sdir, &state_cfg.kind, &state_cfg.glob, probe.limits);
    let (started_at_secs, started_at_ns) = now_epoch_secs_and_ns();

    let armed = ArmedResumeLaunch {
        game_id: game
            .get("game_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        launch_id: launch_id.to_owned(),
        adapter_id: adapter.adapter_id.clone(),
        emulator_version: emulator_fingerprint(Some(adapter)),
        effective_core: plan.effective_core.clone(),
        kind: state_cfg.kind.clone(),
        slot: raw_slot,
        precedence: plan.precedence.to_owned(),
        state_dir: sdir.to_path_buf(),
        expected_output_rel,
        expected_globs: state_cfg.glob.clone(),
        template: state_cfg.template.clone(),
        capture: state_cfg.capture.clone(),
        capture_armed: capture_rearm,
        is_explicit_resume: true,
        resumed_file: Some(target_rel.to_owned()),
        resumed_capture_id: resumed_capture_id.clone(),
        started_at_secs,
        started_at_ns,
        pre_launch_snapshot_taken: true,
        pre_launch_files,
        staged_files,
        previous_capture_id,
        previous_file,
        rom_stem,
        warnings: warnings.clone(),
    };

    Ok(ArmedLaunchResult {
        args: final_args,
        armed: Some(armed),
        warnings,
        resumed_from_state: true,
        state_file: Some(target_rel.to_owned()),
        capture_id: resumed_capture_id,
    })
}

/// Backward-compatible wrapper preserved for existing callers (`moments.rs`, tests).
///
/// Handles `"moments/..."` snapshot paths independently of rolling `state.json` (B4),
/// stages RetroArch/MAME cleanly, refuses unsafe legacy `-s` templates, and enforces Hardcore.
#[allow(clippy::too_many_arguments)]
pub fn inject_resume_args(
    game: &Value,
    args: &[String],
    profiles: &Map<String, Value>,
    settings: &Map<String, Value>,
    adapters: &[Adapter],
    resume: Option<&str>,
    data_parent: &Path,
    allow_stale: bool,
) -> Result<Vec<String>, String> {
    let (adapter_opt, precedence) = adapter_for_launch(game, profiles, adapters);
    let effective_core = adapter_opt
        .as_ref()
        .map(|a| {
            let prefix = detect_adapter_prefix(a);
            effective_core_for_adapter(a, &prefix)
        })
        .unwrap_or_default();
    let plan = LaunchPlan {
        args: args.to_vec(),
        cwd: String::new(),
        precedence,
        warnings: Vec::new(),
        adapter: adapter_opt.clone(),
        effective_core,
    };

    // Handle explicit immutable Moment paths (`moments/...`) independently of rolling state.json!
    if let Some(req) = resume
        && req.replace('\\', "/").starts_with("moments/")
    {
        if !settings
            .get("quick_resume_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(true)
        {
            return Err("Quick Resume is disabled in Settings.".to_owned());
        }
        let Some(ref adapter) = plan.adapter else {
            return Err("No state-capable adapter is configured for this game.".to_owned());
        };
        let state_cfg = adapter_state(Some(adapter));
        if state_cfg.kind == "none" {
            return Err("No state-capable adapter is configured for this game.".to_owned());
        }
        if let Some(unsafe_msg) = detect_unsafe_state_template(adapter) {
            return Err(unsafe_msg);
        }
        if is_hardcore_restricted(game, Some(adapter), settings) {
            return Err(
                "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled."
                    .to_owned(),
            );
        }
        let sdir = state_dir_for(game, data_parent)?;
        let target = safe_state_file(&sdir, req)
            .ok_or_else(|| "The requested Moment state file is missing.".to_owned())?;
        streaming_sha256_bounded(&target, CaptureLimits::default().max_state_bytes)
            .map_err(|e| format!("The requested Moment state file failed validation ({e:?})."))?;
        let raw_slot = validate_resume_slot(game.get("resume_slot").and_then(Value::as_str))?;
        let res = arm_explicit_load(
            &plan,
            adapter,
            &state_cfg,
            game,
            None,
            &sdir,
            &req.replace('\\', "/"),
            &target,
            None,
            None,
            raw_slot,
            "",
            None,
            None,
            rom_stem_for(game).unwrap_or_default(),
            &ResumeProbeOptions::default(),
        )
        .map_err(|e| e.message)?;
        return Ok(res.args);
    }

    let request = match resume {
        None => ResumeRequest::CleanPlay,
        Some("") | Some("latest") => ResumeRequest::Latest {
            expected_capture_id: None,
            allow_stale,
        },
        Some(rel) => ResumeRequest::File {
            relative_path: rel.to_owned(),
            expected_capture_id: None,
            allow_stale,
        },
    };
    let res = arm_resume_launch(&plan, game, settings, None, data_parent, "", request)
        .map_err(|e| e.message)?;
    Ok(res.args)
}

// ---------------------------------------------------------------------------
// Post-session generation-first capture & retention (B2.2, B3)
// ---------------------------------------------------------------------------

fn state_suffix(path: &Path) -> String {
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    if name.ends_with(".state.auto") || name.ends_with(".state") {
        return ".state".to_owned();
    }
    path.extension()
        .and_then(|e| e.to_str())
        .map(|e| format!(".{e}"))
        .unwrap_or_else(|| ".state".to_owned())
}

/// Thumbnail image suffixes a library media path may have.
const THUMBNAIL_SUFFIXES: &[&str] = &["png", "jpg", "jpeg", "webp", "gif", "bmp", "avif"];

/// `Super.Mario.World.state.auto` -> `Super.Mario.World`.
///
/// Only the known capture suffixes are stripped. Trimming the last dotted
/// segment instead turned `Super.Mario.World.state.auto` into `Super.Mario`, so
/// the screenshot the emulator wrote was never found (PP-267).
fn state_stem(name: &str) -> String {
    let lower = name.to_lowercase();
    for suffix in [".state.auto", ".state"] {
        if lower.ends_with(suffix) {
            return name[..name.len() - suffix.len()].to_owned();
        }
    }
    Path::new(name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or(name)
        .to_owned()
}

/// State-relative PNG names a capture may have left, most specific first.
///
/// RetroArch writes `<rom>.state.auto.png` / `<rom>.png` in the state root; MAME
/// writes the thumbnail beside its per-machine `auto.sta`
/// (`pacman/auto.sta.png`), so the capture's own subdirectory is searched too
/// (PP-267).
fn thumbnail_candidate_names(picked: &Path) -> Vec<String> {
    let Some(name) = picked.file_name().and_then(|n| n.to_str()) else {
        return Vec::new();
    };
    let stem = state_stem(name);
    let mut names = vec![format!("{name}.png")];
    if !stem.is_empty() && stem != name {
        names.push(format!("{stem}.png"));
    }
    if let Some(parent) = picked
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
    {
        names.push(format!("{parent}/{name}.png"));
        if !stem.is_empty() && stem != name {
            names.push(format!("{parent}/{stem}.png"));
        }
    }
    names.dedup();
    names
}

/// An image path the library may copy into a resume thumbnail.
///
/// The fallback used to read *any* absolute path a game record carried, so an
/// imported library JSON could point `cover` at `/etc/hosts` and have it copied
/// into the resume state directory. Only a regular image file inside the
/// library's data tree qualifies (PP-267).
fn approved_thumbnail_source(game: &Value, key: &str, data_parent: &Path) -> Option<PathBuf> {
    let media = game.get(key).and_then(Value::as_str).unwrap_or("").trim();
    if media.is_empty() {
        return None;
    }
    let mut src = PathBuf::from(media);
    if !src.is_absolute() {
        src = data_parent.join(media);
    }
    let ext = src.extension().and_then(|e| e.to_str())?;
    if !THUMBNAIL_SUFFIXES
        .iter()
        .any(|allowed| ext.eq_ignore_ascii_case(allowed))
    {
        return None;
    }
    let smeta = fs::symlink_metadata(&src).ok()?;
    if is_symlink_or_reparse(&smeta)
        || !smeta.file_type().is_file()
        || smeta.len() > 32 * 1024 * 1024
    {
        return None;
    }
    // `data_parent/media` is already inside `data_parent`, so one containment
    // check covers both the library's media root and any other library-owned
    // image path.
    let resolved = fs::canonicalize(&src).ok()?;
    let root = fs::canonicalize(data_parent).unwrap_or_else(|_| data_parent.to_path_buf());
    if resolved != root && resolved.starts_with(&root) {
        Some(resolved)
    } else {
        None
    }
}

fn select_thumbnail(state_dir: &Path, game: &Value, data_parent: &Path, picked: &Path) -> String {
    for cand_name in thumbnail_candidate_names(picked) {
        if safe_state_file(state_dir, &cand_name).is_some() {
            return cand_name;
        }
    }
    for key in ["screenshot", "cover", "background", "thumbnail"] {
        let Some(src) = approved_thumbnail_source(game, key, data_parent) else {
            continue;
        };
        let ext = src
            .extension()
            .and_then(|e| e.to_str())
            .filter(|e| e.chars().all(|c| c.is_ascii_alphanumeric()))
            .unwrap_or("png");
        let dest_name = format!("thumb.{ext}");
        if let Ok(dest) = safe_state_dest(state_dir, &dest_name)
            && atomic_copy_state_file(&src, &dest, 32 * 1024 * 1024).is_ok()
        {
            return dest_name;
        }
    }
    String::new()
}

fn uses_in_place_slot_storage(armed: &ArmedResumeLaunch) -> bool {
    if armed.kind == "retroarch" {
        return false;
    }
    let tpl = armed.template.join(" ");
    !tpl.contains("{state_path}") && !tpl.contains("{state_name}")
}

fn enforce_generation_retention(
    state_dir: &Path,
    retained_files: &HashSet<String>,
    retention: usize,
) {
    // 1. Prune excess generation files in `generations/`, NEVER touching retained files or moments/.
    let gen_dir = state_dir.join(GENERATIONS_DIRNAME);
    if let Ok(gmeta) = fs::symlink_metadata(&gen_dir)
        && !is_symlink_or_reparse(&gmeta)
        && gmeta.file_type().is_dir()
        && let Ok(rd) = fs::read_dir(&gen_dir)
    {
        for ent in rd.flatten() {
            let path = ent.path();
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if is_symlink_or_reparse(&meta) || !meta.file_type().is_file() {
                continue;
            }
            let rel = format!(
                "{GENERATIONS_DIRNAME}/{}",
                ent.file_name().to_string_lossy()
            );
            if !retained_files.contains(&rel) {
                let _ = fs::remove_file(&path);
            }
        }
    }

    // 2. Also prune legacy `archive/` entries beyond retention (never following symlinks).
    let arch_dir = state_dir.join(ARCHIVE_DIRNAME);
    if let Ok(ameta) = fs::symlink_metadata(&arch_dir)
        && !is_symlink_or_reparse(&ameta)
        && ameta.file_type().is_dir()
        && let Ok(rd) = fs::read_dir(&arch_dir)
    {
        let mut archived: Vec<(u128, PathBuf)> = rd
            .flatten()
            .filter_map(|e| {
                let p = e.path();
                let m = fs::symlink_metadata(&p).ok()?;
                if is_symlink_or_reparse(&m) || !m.file_type().is_file() {
                    return None;
                }
                Some((metadata_mtime_ns(&m), p))
            })
            .collect();
        archived.sort_by_key(|a| std::cmp::Reverse(a.0));
        for (_, stale) in archived.into_iter().skip(retention.saturating_sub(1)) {
            let _ = fs::remove_file(stale);
        }
    }
}

/// Primary post-exit collector for `launch_engine.rs` (Work Packages B2 & B3).
///
/// Accepts only fresh, complete, nonempty regular files inside `armed.state_dir`, within all
/// configured bounds (`256 MiB`, `256` candidates, `4` depth levels). Writes and fsyncs the new
/// generation file FIRST, then atomically publishes `state.json`. Only after commit succeeds does
/// it clean scratch files and prune older generations — never touching immutable `moments/`.
/// Any failure or bound violation preserves the previous committed state intact.
pub fn collect_resume_capture(
    armed: &ArmedResumeLaunch,
    settings: &Map<String, Value>,
    game: &Value,
    data_parent: &Path,
    session_confirmed: bool,
    limits: CaptureLimits,
) -> CaptureOutcome {
    // Every skip leaves the launch's staged scratch files unreferenced, so they are
    // removed here. On an unclean exit nothing is promoted and a staged MAME
    // `<machine>/<slot>.sta` used to stay behind in the state directory forever
    // (RH-135). `previous_file` is never touched.
    let skip = |reason: &str| {
        cleanup_aborted_staging(armed);
        CaptureOutcome {
            captured: false,
            reason: reason.to_owned(),
            meta: None,
            preserved_previous: true,
        }
    };

    if !session_confirmed {
        return skip("unconfirmed-session");
    }
    if !settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
    {
        return skip("disabled");
    }
    if !armed.capture_armed || armed.kind == "none" || armed.capture.is_empty() {
        return skip("capture-unsupported");
    }
    let Ok(expected_sdir) = state_dir_for(game, data_parent) else {
        return skip("invalid-state-dir");
    };
    let sdir = &armed.state_dir;
    if fs::canonicalize(sdir).ok() != fs::canonicalize(&expected_sdir).ok()
        && sdir != &expected_sdir
    {
        return skip("state-dir-mismatch");
    }
    if let Ok(meta) = fs::symlink_metadata(sdir)
        && is_symlink_or_reparse(&meta)
    {
        return skip("symlink-escape");
    }

    let scanned = match scan_state_candidates(sdir, &armed.kind, &armed.expected_globs, limits) {
        Ok(list) => list,
        Err(ScanError::DepthLimitExceeded) => return skip("depth-limit-exceeded"),
        Err(ScanError::CandidateLimitExceeded) => return skip("candidate-limit-exceeded"),
    };
    if scanned.is_empty() {
        return skip("no-new-state");
    }

    let pre_map: HashMap<&str, &PreLaunchFileIdentity> = armed
        .pre_launch_files
        .iter()
        .map(|p| (p.rel_path.as_str(), p))
        .collect();
    let staged_set: HashSet<&str> = armed.staged_files.iter().map(String::as_str).collect();
    let existing_meta = match load_meta_checked(sdir) {
        MetaLoadState::Valid(m) => Some(m),
        _ => None,
    };
    let existing_file_rel = existing_meta
        .as_ref()
        .and_then(|m| m.get("file"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let existing_sha = existing_meta
        .as_ref()
        .and_then(|m| m.get("sha256"))
        .and_then(Value::as_str)
        .unwrap_or("");

    struct VerifiedFresh {
        cand: ScannedCandidate,
        sha256: String,
        size: u64,
        mtime_ns: u128,
        matches_expected: bool,
    }

    let mut fresh_list: Vec<VerifiedFresh> = Vec::new();
    let mut saw_oversize = false;
    let mut saw_incomplete = false;

    for cand in scanned {
        if cand.size == 0 {
            continue;
        }
        if cand.size > limits.max_state_bytes {
            saw_oversize = true;
            continue;
        }
        let (sha256, size, mtime_ns) =
            match streaming_sha256_bounded(&cand.path, limits.max_state_bytes) {
                Ok(v) => v,
                Err(FileIntegrityError::SizeLimitExceeded) => {
                    saw_oversize = true;
                    continue;
                }
                Err(FileIntegrityError::Incomplete) => {
                    saw_incomplete = true;
                    continue;
                }
                Err(_) => continue,
            };

        // Freshness verification — time alone is insufficient!
        let is_staged = staged_set.contains(cand.rel_posix.as_str());
        if let Some(pre) = pre_map.get(cand.rel_posix.as_str()) {
            let content_changed = pre.sha256 != sha256 || pre.size != size;
            let time_advanced = mtime_ns > pre.mtime_ns;
            if is_staged && !content_changed && !time_advanced {
                continue; // Unmodified staged resume input; emulator did not save anew.
            }
            if !content_changed && !time_advanced {
                continue; // Identical pre-existing file untouched by this session.
            }
            if is_staged && !content_changed {
                // Staged input touched without changing bytes — still reject unless expected output.
                if armed.expected_output_rel.as_deref() != Some(cand.rel_posix.as_str()) {
                    continue;
                }
            }
        } else if !armed.pre_launch_snapshot_taken && armed.started_at_ns > 0 {
            // Fallback freshness check when no pre-launch snapshot was captured (legacy caller).
            let same_as_committed = !existing_file_rel.is_empty()
                && cand.rel_posix == existing_file_rel
                && !existing_sha.is_empty()
                && existing_sha.eq_ignore_ascii_case(&sha256);
            if same_as_committed {
                continue;
            }
            if mtime_ns <= armed.started_at_ns {
                continue;
            }
        }

        let matches_expected = armed
            .expected_output_rel
            .as_deref()
            .is_some_and(|exp| exp == cand.rel_posix);
        fresh_list.push(VerifiedFresh {
            cand,
            sha256,
            size,
            mtime_ns,
            matches_expected,
        });
    }

    if fresh_list.is_empty() {
        if saw_oversize {
            return skip("size-limit-exceeded");
        }
        if saw_incomplete {
            return skip("incomplete-file");
        }
        return skip("no-new-state");
    }

    // Restrict automatic adoption to expected output when armed adapter declares one:
    // if an expected output file is present among fresh candidates, adopt it; if not and
    // multiple non-expected fresh files tie with identical timestamps and different hashes,
    // refuse as ambiguous rather than guessing.
    let picked = if let Some(pos) = fresh_list.iter().position(|f| f.matches_expected) {
        fresh_list.swap_remove(pos)
    } else {
        fresh_list.sort_by_key(|a| std::cmp::Reverse(a.mtime_ns));
        if fresh_list.len() > 1
            && fresh_list[0].mtime_ns == fresh_list[1].mtime_ns
            && fresh_list[0].sha256 != fresh_list[1].sha256
        {
            return skip("ambiguous-state");
        }
        fresh_list.remove(0)
    };

    let capture_id = format!("capture-{}", &Uuid::new_v4().simple().to_string()[..24]);
    let in_place = uses_in_place_slot_storage(armed);

    let (committed_rel, committed_abs, committed_sha, committed_size) = if in_place {
        (
            picked.cand.rel_posix.clone(),
            picked.cand.path.clone(),
            picked.sha256.clone(),
            picked.size,
        )
    } else {
        let gen_dir = sdir.join(GENERATIONS_DIRNAME);
        if let Ok(gmeta) = fs::symlink_metadata(&gen_dir)
            && is_symlink_or_reparse(&gmeta)
        {
            return skip("symlink-escape");
        }
        let suffix = state_suffix(&picked.cand.path);
        let gen_rel = format!("{GENERATIONS_DIRNAME}/{capture_id}{suffix}");
        let Ok(gen_dest) = safe_state_dest(sdir, &gen_rel) else {
            return skip("symlink-escape");
        };
        let (sha, size, _) =
            match atomic_copy_state_file(&picked.cand.path, &gen_dest, limits.max_state_bytes) {
                Ok(v) => v,
                Err(FileIntegrityError::SizeLimitExceeded) => return skip("size-limit-exceeded"),
                Err(FileIntegrityError::Incomplete) => return skip("incomplete-file"),
                Err(_) => return skip("io-error"),
            };
        (gen_rel, gen_dest, sha, size)
    };

    let retention = settings
        .get("state_retention")
        .and_then(Value::as_u64)
        .unwrap_or(1)
        .clamp(1, ARCHIVE_LIMIT as u64) as usize;

    // Build updated retained generations history (without deleting previous generation yet!).
    // Explicit UTC.  A bare stamp is re-read as *local* time by
    // `Date.parse`, which shifted shelf dates and the "bookmark is older"
    // comparison by the host's whole UTC offset (PP-204).
    let captured_at = Timestamp::now().strftime("%Y-%m-%dT%H:%M:%SZ").to_string();
    let new_gen_entry = json!({
        "capture_id": capture_id,
        "file": committed_rel,
        "sha256": committed_sha,
        "size": committed_size,
        "captured_at": captured_at,
        "launch_id": armed.launch_id,
    });
    let mut generations: Vec<Value> = vec![new_gen_entry];
    let mut seen_gen_files: HashSet<String> = HashSet::from([committed_rel.clone()]);

    if let Some(ref prev_meta) = existing_meta {
        if let Some(prev_arr) = prev_meta.get("generations").and_then(Value::as_array) {
            for item in prev_arr {
                if generations.len() >= retention {
                    break;
                }
                if let Some(f) = item.get("file").and_then(Value::as_str)
                    && !f.is_empty()
                    && seen_gen_files.insert(f.to_owned())
                {
                    generations.push(item.clone());
                }
            }
        } else if let Some(prev_file) = prev_meta.get("file").and_then(Value::as_str)
            && !prev_file.is_empty()
            && generations.len() < retention
            && seen_gen_files.insert(prev_file.to_owned())
        {
            generations.push(json!({
                "capture_id": prev_meta.get("capture_id").and_then(Value::as_str).unwrap_or(""),
                "file": prev_file,
                "sha256": prev_meta.get("sha256").and_then(Value::as_str).unwrap_or(""),
                "size": prev_meta.get("size").and_then(Value::as_u64).unwrap_or(0),
                "captured_at": prev_meta.get("captured_at").and_then(Value::as_str).unwrap_or(""),
                "launch_id": prev_meta.get("launch_id").and_then(Value::as_str).unwrap_or(""),
            }));
        }
    }

    let machine = if picked.cand.rel_posix.contains('/') {
        picked
            .cand
            .rel_posix
            .split('/')
            .next()
            .and_then(safe_single_filename_component)
    } else {
        None
    };

    let thumbnail = select_thumbnail(sdir, game, data_parent, &picked.cand.path);
    let mut meta_obj = Map::new();
    meta_obj.insert("schema_version".into(), json!(2));
    meta_obj.insert("game_id".into(), json!(armed.game_id));
    meta_obj.insert("adapter_id".into(), json!(armed.adapter_id));
    meta_obj.insert("emulator_version".into(), json!(armed.emulator_version));
    meta_obj.insert("effective_core".into(), json!(armed.effective_core));
    meta_obj.insert("kind".into(), json!(armed.kind));
    meta_obj.insert("slot".into(), json!(armed.slot));
    meta_obj.insert("capture_id".into(), json!(capture_id));
    meta_obj.insert("file".into(), json!(committed_rel));
    meta_obj.insert("sha256".into(), json!(committed_sha));
    meta_obj.insert("size".into(), json!(committed_size));
    meta_obj.insert("captured_at".into(), json!(captured_at));
    meta_obj.insert("thumbnail".into(), json!(thumbnail));
    meta_obj.insert("launch_id".into(), json!(armed.launch_id));
    meta_obj.insert("generations".into(), Value::Array(generations));
    if let Some(m) = machine {
        meta_obj.insert("machine".into(), json!(m));
    }
    let meta_val = Value::Object(meta_obj);

    // Atomically publish state.json — refusing symlinks!
    let meta_path = sdir.join(STATE_META);
    if has_symlink_within(sdir, &meta_path) {
        if !in_place {
            let _ = fs::remove_file(&committed_abs);
        }
        return skip("symlink-escape");
    }
    let Ok(meta_text) = serde_json::to_string_pretty(&meta_val) else {
        if !in_place {
            let _ = fs::remove_file(&committed_abs);
        }
        return skip("commit-failed");
    };
    if atomic_write_text(&meta_path, &meta_text, 0o600).is_err() {
        // Failed commit: clean up uncommitted generation and leave previous state untouched!
        if !in_place {
            let _ = fs::remove_file(&committed_abs);
        }
        return skip("commit-failed");
    }

    // ONLY AFTER state.json commit succeeded:
    // 1. Clean scratch emulator output file (e.g. <rom>.state.auto or <machine>/auto.sta).
    if !in_place {
        remove_unreferenced_scratch(sdir, &picked.cand.rel_posix, Some(&committed_rel));
        for staged in &armed.staged_files {
            remove_unreferenced_scratch(sdir, staged, Some(&committed_rel));
        }
    }
    // 2. Prune older generations beyond `state_retention` (1..=20), NEVER touching moments/.
    enforce_generation_retention(sdir, &seen_gen_files, retention);

    CaptureOutcome {
        captured: true,
        reason: "ok".to_owned(),
        meta: Some(meta_val),
        preserved_previous: false,
    }
}

/// Backward-compatible collector preserved for callers without an `ArmedResumeLaunch`.
pub fn collect_resume_state(
    game: &Value,
    settings: &Map<String, Value>,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_parent: &Path,
    launch_id: &str,
    started_at_secs: Option<f64>,
) -> Option<Value> {
    collect_resume_state_with_limits(
        game,
        settings,
        profiles,
        adapters,
        data_parent,
        launch_id,
        started_at_secs,
        CaptureLimits::default(),
    )
    .meta
}

#[allow(clippy::too_many_arguments)]
pub fn collect_resume_state_with_limits(
    game: &Value,
    settings: &Map<String, Value>,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_parent: &Path,
    launch_id: &str,
    started_at_secs: Option<f64>,
    limits: CaptureLimits,
) -> CaptureOutcome {
    let skip = |reason: &str| CaptureOutcome {
        captured: false,
        reason: reason.to_owned(),
        meta: None,
        preserved_previous: true,
    };
    if !settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
    {
        return skip("disabled");
    }
    let (eff_game, eff_profiles, _) = effective_launch_inputs(game, profiles, settings);
    let (adapter_opt, precedence) = adapter_for_launch(&eff_game, &eff_profiles, adapters);
    let Some(adapter) = adapter_opt else {
        return skip("unsupported-adapter");
    };
    if detect_unsafe_state_template(&adapter).is_some() {
        return skip("unsafe-legacy-template");
    }
    if is_hardcore_restricted(&eff_game, Some(&adapter), settings) {
        return skip("ra-hardcore-restricted");
    }
    let state_cfg = adapter_state(Some(&adapter));
    if !has_auto_capture(&state_cfg) {
        return skip("capture-unsupported");
    }
    let Ok(sdir) = state_dir_for(&eff_game, data_parent) else {
        return skip("invalid-state-dir");
    };
    let prefix = detect_adapter_prefix(&adapter);
    let effective_core = effective_core_for_adapter(&adapter, &prefix);
    let raw_slot = validate_resume_slot(eff_game.get("resume_slot").and_then(Value::as_str))
        .unwrap_or_default();
    let started_ns = started_at_secs
        .map(|s| (s.max(0.0) * 1e9) as u128)
        .unwrap_or(0);
    let expected_output_rel = if is_retroarch_adapter(&adapter) {
        retroarch_auto_state_rel(&eff_game)
    } else if is_mame_adapter(&adapter) {
        mame_machine_for(&eff_game, None, None).map(|m| format!("{m}/auto.sta"))
    } else {
        None
    };

    let armed = ArmedResumeLaunch {
        game_id: eff_game
            .get("game_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        launch_id: launch_id.to_owned(),
        adapter_id: adapter.adapter_id.clone(),
        emulator_version: emulator_fingerprint(Some(&adapter)),
        effective_core,
        kind: state_cfg.kind.clone(),
        slot: raw_slot,
        precedence: precedence.to_owned(),
        state_dir: sdir,
        expected_output_rel,
        expected_globs: state_cfg.glob.clone(),
        template: state_cfg.template.clone(),
        capture: state_cfg.capture.clone(),
        capture_armed: true,
        is_explicit_resume: false,
        resumed_file: None,
        resumed_capture_id: None,
        started_at_secs: started_at_secs.unwrap_or(0.0),
        started_at_ns: started_ns,
        pre_launch_snapshot_taken: false,
        pre_launch_files: Vec::new(),
        staged_files: Vec::new(),
        previous_capture_id: None,
        previous_file: None,
        rom_stem: rom_stem_for(&eff_game).unwrap_or_default(),
        warnings: Vec::new(),
    };
    collect_resume_capture(&armed, settings, &eff_game, data_parent, true, limits)
}

// ---------------------------------------------------------------------------
// Status & Discard (B2, B4)
// ---------------------------------------------------------------------------

pub fn resume_status(
    game: &Value,
    settings: &Map<String, Value>,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_parent: &Path,
) -> Value {
    resume_status_with_options(
        game,
        settings,
        profiles,
        adapters,
        data_parent,
        &ResumeProbeOptions::default(),
    )
}

pub fn resume_status_with_options(
    game: &Value,
    settings: &Map<String, Value>,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_parent: &Path,
    probe: &ResumeProbeOptions,
) -> Value {
    let (eff_game, eff_profiles, _) = effective_launch_inputs(game, profiles, settings);
    let (adapter_opt, precedence) = adapter_for_launch(&eff_game, &eff_profiles, adapters);
    resume_status_for_resolved(
        &eff_game,
        adapter_opt.as_ref(),
        precedence,
        settings,
        data_parent,
        probe,
    )
}

pub fn resume_status_for_plan(
    plan: &LaunchPlan,
    game: &Value,
    settings: &Map<String, Value>,
    data_parent: &Path,
    probe: &ResumeProbeOptions,
) -> Value {
    resume_status_for_resolved(
        game,
        plan.adapter.as_ref(),
        plan.precedence,
        settings,
        data_parent,
        probe,
    )
}

fn resume_status_for_resolved(
    game: &Value,
    adapter_opt: Option<&Adapter>,
    precedence: &str,
    settings: &Map<String, Value>,
    data_parent: &Path,
    probe: &ResumeProbeOptions,
) -> Value {
    let state = adapter_state(adapter_opt);
    let enabled = settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let adapter_id = adapter_opt
        .map(|a| a.adapter_id.clone())
        .unwrap_or_default();
    let effective_core = adapter_opt
        .map(|a| {
            let prefix = detect_adapter_prefix(a);
            effective_core_for_adapter(a, &prefix)
        })
        .unwrap_or_default();
    let unsafe_reason = adapter_opt.and_then(detect_unsafe_state_template);
    let hardcore = is_hardcore_restricted(game, adapter_opt, settings);

    let mut status = json!({
        "game_id": game.get("game_id").and_then(Value::as_str).unwrap_or(""),
        "enabled": enabled,
        "capable": false,
        "kind": state.kind,
        "capture": false,
        "adapter_id": adapter_id,
        "effective_core": effective_core,
        "precedence": precedence,
        "available": false,
        "stale": false,
        "adapter_changed": false,
        "slot_changed": false,
        "corrupt": false,
        "hardcore_restricted": hardcore,
        "unsafe_template": unsafe_reason.is_some(),
        "manual_slots_detected": false,
        "state": Value::Null,
        "reason": "ok",
        "reason_detail": "",
        "capture_blocked_reason": "",
    });

    let path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let shelf = game.get("shelf").and_then(Value::as_bool).unwrap_or(false);
    let manual = game
        .get("manual_entry")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if shelf || manual || path.is_empty() || !Path::new(path).exists() {
        status["reason"] = json!("missing-path");
        status["reason_detail"] = json!("The game file or drive is currently unavailable.");
        return status;
    }
    let Some(adapter) = adapter_opt else {
        if matches!(precedence, "game_launch" | "platform_profile") {
            status["reason"] = json!("custom-launch");
            status["reason_detail"] = json!(
                "Games using a custom launch command or platform profile do not use Quick Resume."
            );
        } else {
            status["reason"] = json!("unsupported-adapter");
        }
        return status;
    };
    if state.kind == "none" {
        status["reason"] = json!("unsupported-adapter");
        return status;
    }
    if let Some(msg) = unsafe_reason {
        status["reason"] = json!("unsafe-legacy-template");
        status["reason_detail"] = json!(msg);
        status["capture_blocked_reason"] = json!(msg);
        return status;
    }

    let Ok(sdir) = state_dir_for(game, data_parent) else {
        status["reason"] = json!("invalid-state-dir");
        return status;
    };
    let manual_slot = detect_retroarch_manual_slots(game, &sdir, adapter, probe);
    let manual_slots_detected = manual_slot.is_some();
    status["manual_slots_detected"] = json!(manual_slots_detected);

    let capture_supported = has_auto_capture(&state) && !hardcore && !manual_slots_detected;
    status["capture"] = json!(capture_supported);
    if manual_slots_detected && let Some(ref slot_path) = manual_slot {
        status["capture_blocked_reason"] = json!(format!(
            "Existing RetroArch manual save slots were detected at {}; automatic capture is disabled to avoid hiding them.",
            slot_path.display()
        ));
    }
    if hardcore {
        status["capable"] = json!(true);
        status["reason"] = json!("ra-hardcore-restricted");
        status["reason_detail"] =
            json!("Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.");
        status["capture_blocked_reason"] =
            json!("RetroAchievements Hardcore mode disables save-state capture and loading.");
        return status;
    }

    status["capable"] = json!(true);

    let meta = match load_meta_checked(&sdir) {
        MetaLoadState::Absent => {
            if manual_slots_detected {
                status["reason"] = json!("manual-slots-isolated");
                status["reason_detail"] = status["capture_blocked_reason"].clone();
            }
            return status;
        }
        MetaLoadState::Corrupt(detail) => {
            status["corrupt"] = json!(true);
            status["reason"] = json!("corrupt-state");
            status["reason_detail"] = json!(detail);
            return status;
        }
        MetaLoadState::Valid(m) => m,
    };

    let game_id = game
        .get("game_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if let Some(meta_gid) = meta
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && !game_id.is_empty()
        && meta_gid != game_id
    {
        status["corrupt"] = json!(true);
        status["reason"] = json!("game-id-mismatch");
        status["reason_detail"] = json!("Stored state metadata belongs to a different game.");
        return status;
    }

    let file_rel = meta
        .get("file")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let Some(target) = safe_state_file(&sdir, &file_rel) else {
        return status;
    };
    let Ok((actual_sha, actual_size, _)) =
        streaming_sha256_bounded(&target, probe.limits.max_state_bytes)
    else {
        status["corrupt"] = json!(true);
        status["reason"] = json!("corrupt-state");
        status["reason_detail"] = json!("Stored state file is empty, oversized, or unreadable.");
        return status;
    };
    if let Some(expected_size) = meta.get("size").and_then(Value::as_u64)
        && expected_size > 0
        && actual_size != expected_size
    {
        status["corrupt"] = json!(true);
        status["reason"] = json!("corrupt-state");
        status["reason_detail"] = json!("Stored state file size does not match recorded metadata.");
        return status;
    }
    if let Some(expected_sha) = meta
        .get("sha256")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && !actual_sha.eq_ignore_ascii_case(expected_sha)
    {
        status["corrupt"] = json!(true);
        status["reason"] = json!("corrupt-state");
        status["reason_detail"] =
            json!("Stored state file checksum does not match recorded metadata.");
        return status;
    }

    let meta_adapter = meta.get("adapter_id").and_then(Value::as_str).unwrap_or("");
    let slot_changed = is_slot_changed(&meta, game);
    let stale = is_stale(Some(&meta), adapter) || slot_changed;
    status["available"] = json!(true);
    status["adapter_changed"] = json!(meta_adapter != adapter.adapter_id);
    status["slot_changed"] = json!(slot_changed);
    status["stale"] = json!(stale);
    if slot_changed {
        status["reason"] = json!("slot-changed");
        status["reason_detail"] = json!("Game resume slot changed since this state was captured.");
    } else if stale {
        status["reason"] = json!("stale-state");
        status["reason_detail"] =
            json!("Stored state was captured by a different adapter, core, or emulator build.");
    }
    status["state"] = json!({
        "file": file_rel,
        "capture_id": meta.get("capture_id").and_then(Value::as_str).unwrap_or(""),
        "captured_at": meta.get("captured_at").and_then(Value::as_str).unwrap_or(""),
        "emulator_version": meta.get("emulator_version").and_then(Value::as_str).unwrap_or(""),
        "adapter_id": meta_adapter,
        "effective_core": meta.get("effective_core").and_then(Value::as_str).unwrap_or(""),
        "slot": meta.get("slot").and_then(Value::as_str).unwrap_or(""),
        "sha256": meta.get("sha256").and_then(Value::as_str).unwrap_or(&actual_sha),
        "thumbnail": meta.get("thumbnail").and_then(Value::as_str).unwrap_or(""),
        "size": actual_size,
        "launch_id": meta.get("launch_id").and_then(Value::as_str).unwrap_or(""),
    });
    status
}

pub fn discard_resume_state(game: &Value, data_parent: &Path) -> Result<bool, String> {
    let sdir = state_dir_for(game, data_parent)?;
    let mut removed = false;
    if let Some(meta) = load_meta(game, data_parent) {
        if let Some(rel) = meta.get("file").and_then(Value::as_str)
            && !rel.replace('\\', "/").starts_with("moments/")
            && let Some(candidate) = safe_state_file(&sdir, rel)
            && fs::remove_file(candidate).is_ok()
        {
            removed = true;
        }
        if let Some(gens) = meta.get("generations").and_then(Value::as_array) {
            for item in gens {
                if let Some(rel) = item.get("file").and_then(Value::as_str)
                    && !rel.replace('\\', "/").starts_with("moments/")
                    && let Some(cand) = safe_state_file(&sdir, rel)
                    && fs::remove_file(cand).is_ok()
                {
                    removed = true;
                }
            }
        }
    }
    let meta_path = sdir.join(STATE_META);
    if let Ok(m) = fs::symlink_metadata(&meta_path)
        && !is_symlink_or_reparse(&m)
        && m.file_type().is_file()
        && fs::remove_file(&meta_path).is_ok()
    {
        removed = true;
    }
    // A corrupt/truncated state.json leaves `load_meta()` empty, so the loop
    // above knows nothing about the captured files: sweep the generation
    // directory itself instead of orphaning up to 256 MiB per capture.
    // `moments/` is never touched (PP-266).
    let gen_dir = sdir.join(GENERATIONS_DIRNAME);
    if let Ok(gm) = fs::symlink_metadata(&gen_dir)
        && !is_symlink_or_reparse(&gm)
        && gm.file_type().is_dir()
        && let Ok(entries) = fs::read_dir(&gen_dir)
    {
        for entry in entries.flatten() {
            let Ok(meta) = entry.metadata() else {
                continue;
            };
            if is_symlink_or_reparse(&meta) || !meta.file_type().is_file() {
                continue;
            }
            if fs::remove_file(entry.path()).is_ok() {
                removed = true;
            }
        }
    }
    Ok(removed)
}

// ---------------------------------------------------------------------------
// Comprehensive Unit & Controlled-Emulator Fixture Tests (B1-B4)
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use crate::defs::{load_adapters, resolve_launch};
    use tempfile::TempDir;

    fn repo_root() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf()
    }

    /// Minimal armed launch pointing at `state_dir`, with `staged` scratch files.
    fn armed_with_staged(state_dir: &Path, staged: Vec<String>) -> ArmedResumeLaunch {
        ArmedResumeLaunch {
            game_id: "g1".to_owned(),
            launch_id: "lid-1".to_owned(),
            adapter_id: "retroarch-nes".to_owned(),
            emulator_version: String::new(),
            effective_core: String::new(),
            kind: "mame".to_owned(),
            slot: "auto".to_owned(),
            precedence: "game_adapter".to_owned(),
            state_dir: state_dir.to_path_buf(),
            expected_output_rel: None,
            expected_globs: Vec::new(),
            template: Vec::new(),
            capture: vec!["{state_dir}/{state_name}".to_owned()],
            capture_armed: true,
            is_explicit_resume: false,
            resumed_file: None,
            resumed_capture_id: None,
            started_at_secs: 0.0,
            started_at_ns: 0,
            pre_launch_snapshot_taken: false,
            pre_launch_files: Vec::new(),
            staged_files: staged,
            previous_capture_id: None,
            previous_file: None,
            rom_stem: "game".to_owned(),
            warnings: Vec::new(),
        }
    }

    #[test]
    fn a_later_appendconfig_file_overrides_an_earlier_one() {
        // RH-139: RetroArch applies `--appendconfig` files left to right with the later
        // file winning, but the merge kept the *first* value of every key and inverted
        // precedence whenever Quick Resume rewrote the flag.
        let dir = TempDir::new().unwrap();
        let managed = dir.path().join("managed.cfg");
        fs::write(&managed, "video_scale = \"1\"\nrewind_enable = \"false\"\n").unwrap();
        let user = dir.path().join("user.cfg");
        fs::write(&user, "video_scale = \"4\"\n").unwrap();
        let argv = vec![
            "retroarch".to_owned(),
            "--appendconfig".to_owned(),
            format!("{}|{}", managed.display(), user.display()),
            "/roms/game.sfc".to_owned(),
        ];
        let (lines, unreadable) = collect_merged_base_ra_lines(&argv, None, "SNES");
        assert!(unreadable.is_empty());
        assert_eq!(
            lines,
            vec![
                "video_scale = \"4\"".to_owned(),
                "rewind_enable = \"false\"".to_owned()
            ],
            "the last value of a key must win while the first position is kept"
        );
    }

    #[test]
    fn state_owned_keys_never_reach_the_merged_config() {
        let dir = TempDir::new().unwrap();
        let managed = dir.path().join("managed.cfg");
        let owned = RA_SESSION_OWNED_KEYS
            .first()
            .copied()
            .unwrap_or("savestate_auto_load");
        fs::write(
            &managed,
            format!("{owned} = \"true\"\nvideo_scale = \"2\"\n"),
        )
        .unwrap();
        let argv = vec![
            "retroarch".to_owned(),
            "--appendconfig".to_owned(),
            managed.to_string_lossy().into_owned(),
            "/roms/game.sfc".to_owned(),
        ];
        let (lines, _) = collect_merged_base_ra_lines(&argv, None, "SNES");
        assert_eq!(lines, vec!["video_scale = \"2\"".to_owned()]);
    }

    #[test]
    fn an_unconfirmed_session_still_removes_its_staged_slot_files() {
        // RH-135: an unclean exit returns before promotion, which used to leave the
        // staged MAME `<machine>/<slot>.sta` behind in the state directory.
        let dir = TempDir::new().unwrap();
        let state_dir = dir.path().join("state");
        let machine_dir = state_dir.join("mame").join("mk2");
        fs::create_dir_all(&machine_dir).unwrap();
        let staged = machine_dir.join("0.sta");
        fs::write(&staged, b"SLOT").unwrap();

        let armed = armed_with_staged(&state_dir, vec!["mame/mk2/0.sta".to_owned()]);
        let outcome = collect_resume_capture(
            &armed,
            &Map::new(),
            &serde_json::json!({"game_id": "g1", "name": "MK2", "path": "/roms/mk2.zip"}),
            dir.path(),
            false,
            CaptureLimits::default(),
        );
        assert!(!outcome.captured);
        assert_eq!(outcome.reason, "unconfirmed-session");
        assert!(
            !staged.exists(),
            "staged slot file must be removed when the session is not promoted"
        );
    }

    fn fake_exe_path(dir: &Path, name: &str) -> PathBuf {
        #[cfg(windows)]
        let p = dir.join(format!("{name}.cmd"));
        #[cfg(not(windows))]
        let p = dir.join(name);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::write(&p, "#!/bin/sh\nexit 0\n").unwrap();
            fs::set_permissions(&p, fs::Permissions::from_mode(0o755)).unwrap();
        }
        #[cfg(not(unix))]
        {
            fs::write(&p, "@echo off\r\nexit /b 0\r\n").unwrap();
        }
        p
    }

    fn make_ra_adapter(exe: &Path, core: &str, template: Vec<&str>) -> Adapter {
        Adapter {
            adapter_id: "retroarch-snes".to_owned(),
            emulator_id: "org.libretro.RetroArch".to_owned(),
            label: "RetroArch".to_owned(),
            platform: "SNES".to_owned(),
            extensions: vec!["sfc".to_owned()],
            native_exe: Some(exe.to_string_lossy().into_owned()),
            native_exe_windows: Some(exe.to_string_lossy().into_owned()),
            native_exe_macos: Some(exe.to_string_lossy().into_owned()),
            flatpak_app_id: None,
            startup_args: vec![
                "-L".to_owned(),
                "{retroarch_core}".to_owned(),
                "{path}".to_owned(),
            ],
            recommended: true,
            priority: 10,
            executable_patterns: vec![],
            schema_version: 2,
            retroarch_core: core.to_owned(),
            bios_path: None,
            bios_sha1: None,
            firmware_path: None,
            firmware_sha1: None,
            core_path: None,
            state: StateConfig {
                kind: "retroarch".to_owned(),
                template: template.into_iter().map(str::to_owned).collect(),
                capture: vec!["--appendconfig".to_owned(), "{state_config}".to_owned()],
                glob: vec!["*.state*".to_owned()],
            },
        }
    }

    #[cfg(unix)]
    fn make_mame_adapter(exe: &Path) -> Adapter {
        Adapter {
            adapter_id: "mame-arcade".to_owned(),
            emulator_id: "org.mamedev.MAME".to_owned(),
            label: "MAME".to_owned(),
            platform: "Arcade".to_owned(),
            extensions: vec!["zip".to_owned()],
            native_exe: Some(exe.to_string_lossy().into_owned()),
            native_exe_windows: Some(exe.to_string_lossy().into_owned()),
            native_exe_macos: Some(exe.to_string_lossy().into_owned()),
            flatpak_app_id: None,
            startup_args: vec!["{path}".to_owned()],
            recommended: true,
            priority: 5,
            executable_patterns: vec![],
            schema_version: 1,
            retroarch_core: String::new(),
            bios_path: None,
            bios_sha1: None,
            firmware_path: None,
            firmware_sha1: None,
            core_path: None,
            state: StateConfig {
                kind: "adapter-cli".to_owned(),
                template: vec![
                    "-autosave".to_owned(),
                    "-state_directory".to_owned(),
                    "{state_dir}".to_owned(),
                    "-state".to_owned(),
                    "{state_name}".to_owned(),
                ],
                capture: vec![
                    "-autosave".to_owned(),
                    "-state_directory".to_owned(),
                    "{state_dir}".to_owned(),
                ],
                glob: vec!["**/*.sta".to_owned()],
            },
        }
    }

    fn isolated_probe() -> ResumeProbeOptions {
        ResumeProbeOptions {
            retroarch_config_paths: Some(Vec::new()),
            limits: CaptureLimits::default(),
        }
    }

    #[test]
    fn bundled_defs_have_zero_unsafe_retroarch_s_flags_and_clean_mame_capture() {
        let adapters = load_adapters(&repo_root(), None);
        let ra: Vec<&Adapter> = adapters
            .iter()
            .filter(|a| a.adapter_id.starts_with("retroarch-"))
            .collect();
        assert_eq!(ra.len(), 23);
        for a in ra {
            assert!(
                detect_unsafe_state_template(a).is_none(),
                "{} still has unsafe template {:?}",
                a.adapter_id,
                a.state.template
            );
            assert!(
                !a.state.template.iter().any(|t| t == "-s"),
                "{} must not pass -s",
                a.adapter_id
            );
            assert!(a.state.template.contains(&"--appendconfig".to_owned()));
        }
        let mame = adapters
            .iter()
            .find(|a| a.adapter_id == "mame-arcade")
            .unwrap();
        assert!(
            !mame.state.capture.contains(&"-state".to_owned()),
            "MAME clean Play capture must not pass -state"
        );
        assert!(mame.state.template.contains(&"-state".to_owned()));
    }

    // PP-203: an older generation must be checked against its own metadata.
    #[test]
    fn generation_meta_selects_the_matching_generation() {
        let meta = json!({
            "file": "generations/new.state",
            "size": 10,
            "sha256": "aa",
            "generations": [
                {"file": "generations/new.state", "size": 10, "sha256": "aa"},
                {"file": "generations/old.state", "size": 5, "sha256": "bb"},
            ],
        });
        let map = meta.as_object().unwrap();
        assert_eq!(
            generation_meta(map, "generations/new.state").unwrap()["sha256"],
            json!("aa")
        );
        assert_eq!(
            generation_meta(map, "generations\\old.state").unwrap()["sha256"],
            json!("bb")
        );
        assert!(generation_meta(map, "generations/unknown.state").is_none());
        assert!(generation_meta(map, "").is_none());
    }

    #[test]
    fn bounded_glob_matches_wildcards_question_mark_compound_and_nested_mame() {
        assert!(match_rel_path_glob("*.state*", "Super Mario.state.auto"));
        assert!(match_rel_path_glob("*.state*", "game.state1"));
        assert!(!match_rel_path_glob("*.state*", "dir/game.state"));
        assert!(match_rel_path_glob("*.s??", "sky.s00"));
        assert!(!match_rel_path_glob("*.s??", "sky.s0"));
        assert!(match_rel_path_glob("**/*.sta", "auto.sta"));
        assert!(match_rel_path_glob("**/*.sta", "pacman/auto.sta"));
        assert!(match_rel_path_glob("**/*.sta", "a/b/c/slot1.sta"));
        assert!(!match_rel_path_glob("**/*.sta", "pacman/auto.png"));
        assert!(match_rel_path_glob("*.p2s*", "SLUS.p2s.backup"));
        assert!(match_rel_path_glob("*.state*", "星のカービィ.state.auto"));
    }

    #[test]
    fn old_signed_pack_shadowing_with_dash_s_is_refused_without_overwriting_local_def() {
        let dir = TempDir::new().unwrap();
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("chrono.sfc");
        fs::write(&rom, b"ROM").unwrap();

        // Simulate an ADR 0061 local override / old signed pack in data_dir/emulator_defs/.
        let local_defs = dir.path().join("data").join("emulator_defs");
        fs::create_dir_all(&local_defs).unwrap();
        let local_yaml = local_defs.join("retroarch-snes.yaml");
        let exe_yaml = exe.to_string_lossy().replace('\\', "\\\\");
        let old_yaml_content = format!(
            concat!(
                "schema_version: 2\n",
                "adapter_id: retroarch-snes\n",
                "emulator_id: org.libretro.RetroArch\n",
                "label: RetroArch\n",
                "platform: SNES\n",
                "extensions: [sfc]\n",
                "native_exe: \"{exe}\"\n",
                "native_exe_windows: \"{exe}\"\n",
                "native_exe_macos: \"{exe}\"\n",
                "flatpak_app_id: org.libretro.RetroArch\n",
                "retroarch_core: snes9x_libretro.so\n",
                "startup_args: [\"-L\", \"{{retroarch_core}}\", \"{{path}}\"]\n",
                "recommended: true\n",
                "priority: 10\n",
                "executable_patterns: []\n",
                "state:\n",
                "  kind: retroarch\n",
                "  template: \"-s {{state_path}} --appendconfig {{state_config}}\"\n",
                "  capture: \"--appendconfig {{state_config}}\"\n",
                "  glob: \"*.state*\"\n",
            ),
            exe = exe_yaml
        );
        fs::write(&local_yaml, &old_yaml_content).unwrap();

        let adapters = load_adapters(&repo_root(), Some(&dir.path().join("data")));
        let game = json!({
            "game_id": "g-shadow",
            "name": "Chrono Trigger",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let profiles = Map::new();
        let settings = Map::new();
        let data_dir = dir.path().join("data");

        let status = resume_status_with_options(
            &game,
            &settings,
            &profiles,
            &adapters,
            &data_dir,
            &isolated_probe(),
        );
        assert_eq!(status["unsafe_template"], json!(true));
        assert_eq!(status["capable"], json!(false));
        assert_eq!(status["capture"], json!(false));
        assert_eq!(status["reason"], json!("unsafe-legacy-template"));

        let plan = resolve_launch(&game, &profiles, &adapters, &data_dir, None).unwrap();
        let clean = arm_resume_launch_with_options(
            &plan,
            &game,
            &settings,
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        assert!(clean.armed.is_none());
        assert!(!clean.args.contains(&"-s".to_owned()));
        assert!(!clean.args.contains(&"--appendconfig".to_owned()));
        assert!(!clean.warnings.is_empty());

        let resume_err = arm_resume_launch_with_options(
            &plan,
            &game,
            &settings,
            None,
            &data_dir,
            "L2",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(resume_err.code, "RESUME_UNSAFE_TEMPLATE");

        // ADR 0061: local override file MUST remain completely untouched.
        assert_eq!(fs::read_to_string(&local_yaml).unwrap(), old_yaml_content);
    }

    #[test]
    fn retroarch_merges_managed_settings_and_never_enables_network_cmd() {
        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("星のカービィ.sfc");
        fs::write(&rom, b"UNICODE-ROM").unwrap();
        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let adapters = vec![adapter];
        let game = json!({
            "game_id": "g-uni",
            "name": "Kirby",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let state = json!({
            "emulator_settings": {
                "retroarch": {
                    "managed": true,
                    "global": {
                        "display_mode": "windowed",
                        "run_ahead": 2,
                        "rewind": true,
                        "upscale": 3
                    }
                }
            }
        });
        let profiles = Map::new();
        let settings = Map::new();

        let plan = resolve_launch(&game, &profiles, &adapters, &data_dir, Some(&state)).unwrap();
        // resolve_launch attached managed settings via --appendconfig.
        assert_eq!(
            plan.args.iter().filter(|a| *a == "--appendconfig").count(),
            1
        );

        let clean = arm_resume_launch_with_options(
            &plan,
            &game,
            &settings,
            Some(&state),
            &data_dir,
            "L-clean",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        // Still exactly ONE --appendconfig flag (merged, not duplicated!).
        assert_eq!(
            clean.args.iter().filter(|a| *a == "--appendconfig").count(),
            1
        );
        assert!(!clean.args.contains(&"-s".to_owned()));
        let cfg_idx = clean
            .args
            .iter()
            .position(|a| a == "--appendconfig")
            .unwrap();
        let cfg_text = fs::read_to_string(&clean.args[cfg_idx + 1]).unwrap();
        assert!(cfg_text.contains("video_fullscreen = \"false\""));
        assert!(cfg_text.contains("run_ahead_enabled = \"true\""));
        assert!(cfg_text.contains("run_ahead_frames = \"2\""));
        assert!(cfg_text.contains("rewind_enable = \"true\""));
        assert!(cfg_text.contains("savestate_auto_save = \"true\""));
        assert!(cfg_text.contains("savestate_auto_load = \"false\""));
        assert!(cfg_text.contains("sort_savestates_by_content_enable = \"false\""));
        assert!(!cfg_text.contains("network_cmd_enable"));
        let armed = clean.armed.unwrap();
        assert_eq!(
            armed.expected_output_rel.as_deref(),
            Some("星のカービィ.state.auto")
        );
    }

    #[test]
    fn manual_slot_isolation_and_readonly_user_config_leave_capture_off() {
        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom_dir = dir.path().join("roms");
        fs::create_dir_all(&rom_dir).unwrap();
        let rom = rom_dir.join("metroid.sfc");
        fs::write(&rom, b"ROM").unwrap();

        // Create a read-only user retroarch.cfg pointing at a separate states directory with a manual slot.
        let user_cfg_dir = dir.path().join("user_ra");
        let user_states_dir = user_cfg_dir.join("states");
        fs::create_dir_all(&user_states_dir).unwrap();
        fs::write(user_states_dir.join("metroid.state1"), b"manual-slot-1").unwrap();
        let user_cfg = user_cfg_dir.join("retroarch.cfg");
        fs::write(
            &user_cfg,
            format!("savestate_directory = \"{}\"\n", user_states_dir.display()),
        )
        .unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&user_cfg, fs::Permissions::from_mode(0o444)).unwrap();
        }

        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let adapters = vec![adapter];
        let game = json!({
            "game_id": "g-manual",
            "name": "Super Metroid",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let probe = ResumeProbeOptions {
            retroarch_config_paths: Some(vec![user_cfg.clone()]),
            limits: CaptureLimits::default(),
        };
        let status = resume_status_with_options(
            &game,
            &Map::new(),
            &Map::new(),
            &adapters,
            &data_dir,
            &probe,
        );
        assert_eq!(status["manual_slots_detected"], json!(true));
        assert_eq!(status["capture"], json!(false));
        assert_eq!(status["reason"], json!("manual-slots-isolated"));

        let plan = resolve_launch(&game, &Map::new(), &adapters, &data_dir, None).unwrap();
        let clean = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &probe,
        )
        .unwrap();
        assert!(clean.armed.is_none());
        assert!(!clean.args.contains(&"--appendconfig".to_owned()));
        assert!(!clean.warnings.is_empty());
        // Read-only user config & manual slot remain completely untouched.
        assert_eq!(
            fs::read(user_states_dir.join("metroid.state1")).unwrap(),
            b"manual-slot-1"
        );
    }

    #[test]
    fn thumbnail_newer_than_state_and_empty_capture_template_and_custom_cmd() {
        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("zelda.sfc");
        fs::write(&rom, b"ROM").unwrap();

        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let adapters = vec![adapter.clone()];
        let game = json!({
            "game_id": "g-thumb",
            "name": "Zelda",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let plan = resolve_launch(&game, &Map::new(), &adapters, &data_dir, None).unwrap();
        let armed = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap()
        .armed
        .unwrap();

        // Write state file, then write a NEWER .state.auto.png thumbnail!
        fs::write(armed.state_dir.join("zelda.state.auto"), b"REAL-STATE").unwrap();
        let png_path = armed.state_dir.join("zelda.state.auto.png");
        std::thread::sleep(std::time::Duration::from_millis(50));
        fs::write(&png_path, b"\x89PNG-NEWER").unwrap();
        if let Ok(f) = fs::File::options().write(true).open(&png_path) {
            let _ =
                f.set_modified(std::time::SystemTime::now() + std::time::Duration::from_secs(2));
        }

        let outcome = collect_resume_capture(
            &armed,
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(outcome.captured);
        let meta = outcome.meta.unwrap();
        let file_rel = meta["file"].as_str().unwrap();
        assert!(file_rel.ends_with(".state"), "picked non-state: {file_rel}");
        assert_eq!(
            fs::read(armed.state_dir.join(file_rel)).unwrap(),
            b"REAL-STATE"
        );

        // Empty capture template is NOT auto-capture support.
        let mut no_cap = adapter.clone();
        no_cap.adapter_id = "dolphin-gc".to_owned();
        no_cap.state = StateConfig {
            kind: "adapter-cli".to_owned(),
            template: vec!["--save_state={state_path}".to_owned()],
            capture: Vec::new(),
            glob: vec!["*.s??".to_owned()],
        };
        let gc_game = json!({
            "game_id": "g-gc",
            "name": "Melee",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "dolphin-gc",
        });
        let status = resume_status_with_options(
            &gc_game,
            &Map::new(),
            &Map::new(),
            &[no_cap.clone()],
            &data_dir,
            &isolated_probe(),
        );
        assert_eq!(status["capable"], json!(true));
        assert_eq!(status["capture"], json!(false));

        // Custom launch command wins precedence and never uses adapter resume.
        let custom_game = json!({
            "game_id": "g-custom",
            "name": "Custom",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "launch": format!("{} {{path}}", exe.display()),
            "emulator_adapter_id": "retroarch-snes",
        });
        let cplan = resolve_launch(&custom_game, &Map::new(), &adapters, &data_dir, None).unwrap();
        assert_eq!(cplan.precedence, "game_launch");
        assert!(cplan.adapter.is_none());
        let cerr = arm_resume_launch_with_options(
            &cplan,
            &custom_game,
            &Map::new(),
            None,
            &data_dir,
            "L-custom",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(cerr.code, "RESUME_UNSUPPORTED");
        assert_eq!(cerr.reason, "custom-launch");
    }

    #[test]
    fn limits_interrupted_promotion_swapped_file_slot_change_core_drift_and_moments() {
        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("ff6.sfc");
        fs::write(&rom, b"ROM").unwrap();
        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let adapters = vec![adapter.clone()];
        let game = json!({
            "game_id": "g-ff6",
            "name": "FF6",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let plan = resolve_launch(&game, &Map::new(), &adapters, &data_dir, None).unwrap();
        let armed1 = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap()
        .armed
        .unwrap();

        // Capture generation 1.
        fs::write(armed1.state_dir.join("ff6.state.auto"), b"GEN-1-BYTES").unwrap();
        let out1 = collect_resume_capture(
            &armed1,
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(out1.captured);
        let meta1 = out1.meta.unwrap();
        let cid1 = meta1["capture_id"].as_str().unwrap().to_owned();
        let file1 = meta1["file"].as_str().unwrap().to_owned();
        let sha1 = meta1["sha256"].as_str().unwrap().to_owned();

        // Plant an immutable Moment snapshot — retention must NEVER prune it!
        let moments_dir = armed1.state_dir.join(MOMENTS_DIRNAME);
        fs::create_dir_all(&moments_dir).unwrap();
        let moment_file = moments_dir.join("moment-keep.state");
        fs::write(&moment_file, b"GEN-1-BYTES").unwrap();
        let moment_meta = json!({
            "file": "moments/moment-keep.state",
            "immutable": true,
            "sha256": sha1,
            "size": 11,
            "adapter_id": "retroarch-snes",
            "emulator_version": emulator_fingerprint(Some(&adapter)),
        });

        // Size limit exceeded skips capture and preserves GEN-1.
        fs::write(armed1.state_dir.join("ff6.state.auto"), vec![b'X'; 64]).unwrap();
        let size_out = collect_resume_capture(
            &armed1,
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits {
                max_state_bytes: 32,
                max_candidates: 256,
                max_depth: 4,
            },
        );
        assert!(!size_out.captured);
        assert_eq!(size_out.reason, "size-limit-exceeded");
        assert!(size_out.preserved_previous);
        assert_eq!(
            load_meta(&game, &data_dir).unwrap()["capture_id"],
            json!(cid1)
        );
        fs::remove_file(armed1.state_dir.join("ff6.state.auto")).unwrap();

        // Candidate limit exceeded skips capture and preserves GEN-1.
        for i in 0..5 {
            fs::write(armed1.state_dir.join(format!("c{i}.state")), b"cand").unwrap();
        }
        let cand_out = collect_resume_capture(
            &armed1,
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits {
                max_state_bytes: MAX_STATE_FILE_BYTES,
                max_candidates: 3,
                max_depth: 4,
            },
        );
        assert!(!cand_out.captured);
        assert_eq!(cand_out.reason, "candidate-limit-exceeded");
        for i in 0..5 {
            let _ = fs::remove_file(armed1.state_dir.join(format!("c{i}.state")));
        }

        // Depth limit exceeded skips capture and preserves GEN-1.
        let deep_dir = armed1.state_dir.join("a/b/c");
        fs::create_dir_all(&deep_dir).unwrap();
        fs::write(deep_dir.join("deep.state"), b"deep").unwrap();
        let depth_out = collect_resume_capture(
            &armed1,
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits {
                max_state_bytes: MAX_STATE_FILE_BYTES,
                max_candidates: 256,
                max_depth: 2,
            },
        );
        assert!(!depth_out.captured);
        assert_eq!(depth_out.reason, "depth-limit-exceeded");
        let _ = fs::remove_dir_all(armed1.state_dir.join("a"));

        // Interrupted promotion: simulate a crash leaving an orphan generation file while
        // state.json still points to GEN-1. GEN-1 must remain valid and loadable!
        fs::write(
            armed1
                .state_dir
                .join(GENERATIONS_DIRNAME)
                .join("capture-orphan.state"),
            b"PARTIAL",
        )
        .unwrap();
        let st = resume_status_with_options(
            &game,
            &Map::new(),
            &Map::new(),
            &adapters,
            &data_dir,
            &isolated_probe(),
        );
        assert_eq!(st["available"], json!(true));
        assert_eq!(st["state"]["capture_id"], json!(cid1));

        // expected_capture_id mismatch returns 409 RESUME_CAPTURE_CHANGED.
        let mis = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L-mis",
            ResumeRequest::Latest {
                expected_capture_id: Some("capture-wrong".to_owned()),
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(mis.status, 409);
        assert_eq!(mis.code, "RESUME_CAPTURE_CHANGED");

        // Changed slot flags stale.
        let mut slot_game = game.clone();
        slot_game["resume_slot"] = json!("slot2");
        let slot_err = arm_resume_launch_with_options(
            &plan,
            &slot_game,
            &Map::new(),
            None,
            &data_dir,
            "L-slot",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(slot_err.status, 409);
        assert_eq!(slot_err.reason, "slot-changed");

        // Stale core flags stale.
        let mut core_game = game.clone();
        core_game["retroarch_core"] = json!("bsnes_libretro.so");
        let core_plan =
            resolve_launch(&core_game, &Map::new(), &adapters, &data_dir, None).unwrap();
        let core_err = arm_resume_launch_with_options(
            &core_plan,
            &core_game,
            &Map::new(),
            None,
            &data_dir,
            "L-core",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(core_err.status, 409);
        assert_eq!(core_err.code, "RESUME_STATE_STALE");

        // Hardcore restriction refuses cleanly with 409.
        let mut hc_settings = Map::new();
        hc_settings.insert("ra_hardcore".into(), json!(true));
        let hc_err = arm_resume_launch_with_options(
            &plan,
            &game,
            &hc_settings,
            None,
            &data_dir,
            "L-hc",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(hc_err.status, 409);
        assert_eq!(hc_err.code, "RESUME_HARDCORE_RESTRICTED");

        // Swapped/corrupted file bytes are rejected (checksum mismatch!).
        fs::write(armed1.state_dir.join(&file1), b"TAMPERED!!!").unwrap();
        let swap_err = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L-swap",
            ResumeRequest::Latest {
                expected_capture_id: None,
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap_err();
        assert_eq!(swap_err.status, 409);
        assert_eq!(swap_err.code, "RESUME_STATE_CORRUPT");

        // Discard rolling state completely; Moment resume MUST STILL SUCCEED independently!
        assert!(discard_resume_state(&game, &data_dir).unwrap());
        assert!(load_meta(&game, &data_dir).is_none());
        assert!(moment_file.is_file(), "discard must never delete moments/");

        let moment_arm = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L-moment",
            ResumeRequest::Moment {
                moment_id: "moment-keep".to_owned(),
                resume_state: moment_meta,
            },
            &isolated_probe(),
        )
        .unwrap();
        assert!(moment_arm.resumed_from_state);
        assert_eq!(
            fs::read(armed1.state_dir.join("ff6.state.auto")).unwrap(),
            b"GEN-1-BYTES"
        );
    }

    #[cfg(unix)]
    #[test]
    fn controlled_emulator_fixture_proves_retroarch_and_mame_clean_vs_resume_roundtrip() {
        use std::os::unix::fs::PermissionsExt;

        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let rom_dir = dir.path().join("roms");
        fs::create_dir_all(&rom_dir).unwrap();

        // --- Part 1: Controlled RetroArch fixture ---
        let ra_rom = rom_dir.join("Chrono Trigger.sfc");
        fs::write(&ra_rom, b"SNES-ROM").unwrap();
        let ra_sram = rom_dir.join("Chrono Trigger.srm");
        fs::write(&ra_sram, b"ORIGINAL-BATTERY-SRAM").unwrap();
        let ra_log = dir.path().join("ra_probe.log");

        let ra_bin = dir.path().join("fake_retroarch");
        let ra_script = format!(
            "#!/bin/sh\n\
             LOG={log:?}\n\
             CFG=\"\"\n\
             ROM=\"\"\n\
             while [ $# -gt 0 ]; do\n\
               case \"$1\" in\n\
                 -s|--save) echo \"HAZARD_S_FLAG=$2\" >> \"$LOG\"; exit 99 ;;\n\
                 --appendconfig) CFG=\"$2\"; shift 2 ;;\n\
                 -L) shift 2 ;;\n\
                 *) ROM=\"$1\"; shift ;;\n\
               esac\n\
             done\n\
             AUTO_SAVE=$(sed -n 's/^savestate_auto_save = \"\\(.*\\)\"/\\1/p' \"$CFG\")\n\
             AUTO_LOAD=$(sed -n 's/^savestate_auto_load = \"\\(.*\\)\"/\\1/p' \"$CFG\")\n\
             STATE_DIR=$(sed -n 's/^savestate_directory = \"\\(.*\\)\"/\\1/p' \"$CFG\")\n\
             STEM=$(basename \"$ROM\" .sfc)\n\
             AUTO_FILE=\"$STATE_DIR/$STEM.state.auto\"\n\
             LOADED=\"CLEAN_BOOT\"\n\
             if [ \"$AUTO_LOAD\" = \"true\" ] && [ -f \"$AUTO_FILE\" ]; then\n\
               LOADED=$(cat \"$AUTO_FILE\")\n\
             fi\n\
             echo \"LOAD=$LOADED AUTO_LOAD=$AUTO_LOAD AUTO_SAVE=$AUTO_SAVE\" >> \"$LOG\"\n\
             if [ \"$AUTO_SAVE\" = \"true\" ]; then\n\
               printf '%s->SAVED' \"$LOADED\" > \"$AUTO_FILE\"\n\
             fi\n",
            log = ra_log.to_string_lossy(),
        );
        fs::write(&ra_bin, ra_script).unwrap();
        fs::set_permissions(&ra_bin, fs::Permissions::from_mode(0o755)).unwrap();

        let ra_adapter = make_ra_adapter(
            &ra_bin,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let ra_game = json!({
            "game_id": "g-ra-rt",
            "name": "Chrono Trigger",
            "platform": "SNES",
            "path": ra_rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let ra_adapters = vec![ra_adapter];

        // Run 1: Clean Play -> boots clean, captures CLEAN_BOOT->SAVED.
        let plan1 = resolve_launch(&ra_game, &Map::new(), &ra_adapters, &data_dir, None).unwrap();
        let arm1 = arm_resume_launch_with_options(
            &plan1,
            &ra_game,
            &Map::new(),
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        assert!(
            Command::new(&arm1.args[0])
                .args(&arm1.args[1..])
                .status()
                .unwrap()
                .success()
        );
        let cap1 = collect_resume_capture(
            arm1.armed.as_ref().unwrap(),
            &Map::new(),
            &ra_game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(cap1.captured);
        // PP-204: `captured_at` must be explicit UTC, or JS `Date.parse` reads
        // the bare stamp as local time and shifts every shelf date.
        let captured_at = cap1.meta.as_ref().unwrap()["captured_at"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(captured_at.ends_with('Z'), "{captured_at}");
        assert!(captured_at.parse::<Timestamp>().is_ok(), "{captured_at}");
        let cid1 = cap1.meta.as_ref().unwrap()["capture_id"]
            .as_str()
            .unwrap()
            .to_owned();

        // Run 2: Explicit Resume of cid1 -> loads CLEAN_BOOT->SAVED, saves CLEAN_BOOT->SAVED->SAVED.
        let plan2 = resolve_launch(&ra_game, &Map::new(), &ra_adapters, &data_dir, None).unwrap();
        let arm2 = arm_resume_launch_with_options(
            &plan2,
            &ra_game,
            &Map::new(),
            None,
            &data_dir,
            "L2",
            ResumeRequest::Latest {
                expected_capture_id: Some(cid1),
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap();
        assert!(
            Command::new(&arm2.args[0])
                .args(&arm2.args[1..])
                .status()
                .unwrap()
                .success()
        );
        let cap2 = collect_resume_capture(
            arm2.armed.as_ref().unwrap(),
            &Map::new(),
            &ra_game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(cap2.captured);

        // Run 3: Clean Play again -> MUST boot clean even though state exists!
        let plan3 = resolve_launch(&ra_game, &Map::new(), &ra_adapters, &data_dir, None).unwrap();
        let arm3 = arm_resume_launch_with_options(
            &plan3,
            &ra_game,
            &Map::new(),
            None,
            &data_dir,
            "L3",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        assert!(
            Command::new(&arm3.args[0])
                .args(&arm3.args[1..])
                .status()
                .unwrap()
                .success()
        );

        let log_lines: Vec<String> = fs::read_to_string(&ra_log)
            .unwrap()
            .lines()
            .map(str::to_owned)
            .collect();
        assert_eq!(
            log_lines,
            vec![
                "LOAD=CLEAN_BOOT AUTO_LOAD=false AUTO_SAVE=true",
                "LOAD=CLEAN_BOOT->SAVED AUTO_LOAD=true AUTO_SAVE=true",
                "LOAD=CLEAN_BOOT AUTO_LOAD=false AUTO_SAVE=true",
            ]
        );
        // Battery SRAM MUST be byte-for-byte untouched!
        assert_eq!(fs::read(&ra_sram).unwrap(), b"ORIGINAL-BATTERY-SRAM");

        // --- Part 2: Controlled MAME fixture (nested machine dir, clean boot vs explicit slot) ---
        let mame_rom = rom_dir.join("pacman.zip");
        fs::write(&mame_rom, b"ZIP-ROM").unwrap();
        let mame_log = dir.path().join("mame_probe.log");
        let mame_bin = dir.path().join("fake_mame");
        let mame_script = format!(
            "#!/bin/sh\n\
             LOG={log:?}\n\
             AUTOSAVE=0\n\
             STATEDIR=\"\"\n\
             SLOT=\"\"\n\
             MACHINE=\"\"\n\
             while [ $# -gt 0 ]; do\n\
               case \"$1\" in\n\
                 -autosave) AUTOSAVE=1; shift ;;\n\
                 -state_directory) STATEDIR=\"$2\"; shift 2 ;;\n\
                 -state) SLOT=\"$2\"; shift 2 ;;\n\
                 -rompath) shift 2 ;;\n\
                 *) MACHINE=\"$1\"; shift ;;\n\
               esac\n\
             done\n\
             MDIR=\"$STATEDIR/$MACHINE\"\n\
             mkdir -p \"$MDIR\"\n\
             LOADED=\"CLEAN_BOOT\"\n\
             if [ -n \"$SLOT\" ] && [ -f \"$MDIR/$SLOT.sta\" ]; then\n\
               LOADED=$(cat \"$MDIR/$SLOT.sta\")\n\
             elif [ \"$AUTOSAVE\" = \"1\" ] && [ -f \"$MDIR/auto.sta\" ]; then\n\
               LOADED=$(cat \"$MDIR/auto.sta\")\n\
             fi\n\
             echo \"LOAD=$LOADED SLOT=$SLOT\" >> \"$LOG\"\n\
             if [ \"$AUTOSAVE\" = \"1\" ]; then\n\
               printf '%s->MAME_SAVED' \"$LOADED\" > \"$MDIR/auto.sta\"\n\
             fi\n",
            log = mame_log.to_string_lossy(),
        );
        fs::write(&mame_bin, mame_script).unwrap();
        fs::set_permissions(&mame_bin, fs::Permissions::from_mode(0o755)).unwrap();

        let mame_adapter = make_mame_adapter(&mame_bin);
        let mame_game = json!({
            "game_id": "g-mame-rt",
            "name": "Pac-Man",
            "platform": "Arcade",
            "path": mame_rom.to_string_lossy(),
            "emulator_adapter_id": "mame-arcade",
        });
        let mame_adapters = vec![mame_adapter];

        // MAME Run 1: Clean Play -> boots clean (no -state, no auto.sta), saves pacman/auto.sta.
        let mp1 = resolve_launch(&mame_game, &Map::new(), &mame_adapters, &data_dir, None).unwrap();
        let ma1 = arm_resume_launch_with_options(
            &mp1,
            &mame_game,
            &Map::new(),
            None,
            &data_dir,
            "M1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        assert!(!ma1.args.contains(&"-state".to_owned()));
        assert!(
            Command::new(&ma1.args[0])
                .args(&ma1.args[1..])
                .status()
                .unwrap()
                .success()
        );
        let mc1 = collect_resume_capture(
            ma1.armed.as_ref().unwrap(),
            &Map::new(),
            &mame_game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(mc1.captured);
        let mcid1 = mc1.meta.as_ref().unwrap()["capture_id"]
            .as_str()
            .unwrap()
            .to_owned();

        // MAME Run 2: Clean Play AGAIN -> MUST still boot clean (scratch auto.sta was cleaned!).
        let mp2 = resolve_launch(&mame_game, &Map::new(), &mame_adapters, &data_dir, None).unwrap();
        let ma2 = arm_resume_launch_with_options(
            &mp2,
            &mame_game,
            &Map::new(),
            None,
            &data_dir,
            "M2",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        assert!(
            Command::new(&ma2.args[0])
                .args(&ma2.args[1..])
                .status()
                .unwrap()
                .success()
        );

        // MAME Run 3: Explicit Resume of mcid1 -> stages pacman/openbox-resume.sta and loads it!
        let mp3 = resolve_launch(&mame_game, &Map::new(), &mame_adapters, &data_dir, None).unwrap();
        let ma3 = arm_resume_launch_with_options(
            &mp3,
            &mame_game,
            &Map::new(),
            None,
            &data_dir,
            "M3",
            ResumeRequest::Latest {
                expected_capture_id: Some(mcid1),
                allow_stale: false,
            },
            &isolated_probe(),
        )
        .unwrap();
        assert!(ma3.args.contains(&"-state".to_owned()));
        assert!(
            Command::new(&ma3.args[0])
                .args(&ma3.args[1..])
                .status()
                .unwrap()
                .success()
        );

        let mame_lines: Vec<String> = fs::read_to_string(&mame_log)
            .unwrap()
            .lines()
            .map(str::to_owned)
            .collect();
        assert_eq!(
            mame_lines,
            vec![
                "LOAD=CLEAN_BOOT SLOT=",
                "LOAD=CLEAN_BOOT SLOT=",
                "LOAD=CLEAN_BOOT->MAME_SAVED SLOT=openbox-resume",
            ]
        );
    }

    #[cfg(unix)]
    #[test]
    fn symlink_escape_rejected_in_state_dir_and_generation_and_meta() {
        use std::os::unix::fs::symlink;

        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let outside = dir.path().join("outside");
        fs::create_dir_all(&outside).unwrap();
        let secret = outside.join("secret.state");
        fs::write(&secret, b"OUTSIDE-SECRET").unwrap();

        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("game.sfc");
        fs::write(&rom, b"ROM").unwrap();
        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let game = json!({
            "game_id": "g-sym",
            "name": "Sym",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let sdir = state_dir_for(&game, &data_dir).unwrap();
        fs::create_dir_all(&sdir).unwrap();

        // Symlink state candidate pointing outside must be ignored.
        symlink(&secret, sdir.join("game.state.auto")).unwrap();
        let plan = resolve_launch(&game, &Map::new(), &[adapter], &data_dir, None).unwrap();
        let arm = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L-sym",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap();
        let out = collect_resume_capture(
            arm.armed.as_ref().unwrap(),
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(!out.captured);
        assert_eq!(fs::read(&secret).unwrap(), b"OUTSIDE-SECRET");

        // Symlink state.json pointing outside must refuse commit without overwriting outside file!
        let outside_meta = outside.join("meta.json");
        fs::write(&outside_meta, "KEEP-OUTSIDE").unwrap();
        let _ = fs::remove_file(sdir.join("game.state.auto"));
        symlink(&outside_meta, sdir.join(STATE_META)).unwrap();
        fs::write(sdir.join("game.state.auto"), b"REAL-NEW-STATE").unwrap();
        let out2 = collect_resume_capture(
            arm.armed.as_ref().unwrap(),
            &Map::new(),
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(!out2.captured);
        assert_eq!(out2.reason, "symlink-escape");
        assert_eq!(fs::read_to_string(&outside_meta).unwrap(), "KEEP-OUTSIDE");
    }

    #[test]
    fn retention_prunes_old_generations_without_pruning_moments_and_recap_schema() {
        let dir = TempDir::new().unwrap();
        let data_dir = dir.path().join("data");
        let exe = fake_exe_path(dir.path(), "retroarch");
        let rom = dir.path().join("mario.sfc");
        fs::write(&rom, b"ROM").unwrap();
        let adapter = make_ra_adapter(
            &exe,
            "snes9x_libretro.so",
            vec!["--appendconfig", "{state_config}"],
        );
        let adapters = vec![adapter];
        let game = json!({
            "game_id": "g-ret",
            "name": "Mario",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "retroarch-snes",
        });
        let plan = resolve_launch(&game, &Map::new(), &adapters, &data_dir, None).unwrap();
        let armed = arm_resume_launch_with_options(
            &plan,
            &game,
            &Map::new(),
            None,
            &data_dir,
            "L1",
            ResumeRequest::CleanPlay,
            &isolated_probe(),
        )
        .unwrap()
        .armed
        .unwrap();

        let moment = armed.state_dir.join(MOMENTS_DIRNAME).join("m-keep.state");
        fs::create_dir_all(moment.parent().unwrap()).unwrap();
        fs::write(&moment, b"IMMUTABLE-MOMENT").unwrap();

        let mut settings = Map::new();
        settings.insert("state_retention".into(), json!(2));

        // Capture gen 1 & gen 2 -> both kept when retention=2
        fs::write(armed.state_dir.join("mario.state.auto"), b"G1").unwrap();
        let out1 = collect_resume_capture(
            &armed,
            &settings,
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(out1.captured);
        let recap1 = out1.to_recap_checkpoint();
        assert_eq!(recap1["status"], json!("saved"));
        assert_eq!(recap1["from_this_launch"], json!(true));
        let f1 = out1.meta.as_ref().unwrap()["file"]
            .as_str()
            .unwrap()
            .to_owned();

        fs::write(armed.state_dir.join("mario.state.auto"), b"G2").unwrap();
        let out2 = collect_resume_capture(
            &armed,
            &settings,
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(out2.captured);
        let f2 = out2.meta.as_ref().unwrap()["file"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(armed.state_dir.join(&f1).is_file());
        assert!(armed.state_dir.join(&f2).is_file());

        // Capture gen 3 with retention=1 -> only gen 3 kept; moments/ untouched!
        settings.insert("state_retention".into(), json!(1));
        fs::write(armed.state_dir.join("mario.state.auto"), b"G3").unwrap();
        let out3 = collect_resume_capture(
            &armed,
            &settings,
            &game,
            &data_dir,
            true,
            CaptureLimits::default(),
        );
        assert!(out3.captured);
        let f3 = out3.meta.as_ref().unwrap()["file"]
            .as_str()
            .unwrap()
            .to_owned();
        assert!(!armed.state_dir.join(&f1).exists());
        assert!(!armed.state_dir.join(&f2).exists());
        assert!(armed.state_dir.join(&f3).is_file());
        assert_eq!(fs::read(&moment).unwrap(), b"IMMUTABLE-MOMENT");

        // Unconfirmed session skips capture and preserves gen 3.
        fs::write(armed.state_dir.join("mario.state.auto"), b"G4-UNCONFIRMED").unwrap();
        let unconfirmed = collect_resume_capture(
            &armed,
            &settings,
            &game,
            &data_dir,
            false,
            CaptureLimits::default(),
        );
        assert!(!unconfirmed.captured);
        assert_eq!(unconfirmed.reason, "unconfirmed-session");
        assert_eq!(
            unconfirmed.to_recap_checkpoint()["status"],
            json!("skipped")
        );
        assert_eq!(load_meta(&game, &data_dir).unwrap()["file"], json!(f3));
    }
}

#[cfg(test)]
mod pp266_267_tests {
    use super::*;

    /// PP-266: a corrupt state.json made every captured generation file an
    /// orphan that no later discard could find.
    #[test]
    fn discarding_a_corrupt_resume_state_removes_its_generations() {
        let root = std::env::temp_dir().join(format!(
            "openbox-pp266-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = fs::remove_dir_all(&root);
        let data_parent = root.join("data");
        fs::create_dir_all(&data_parent).unwrap();
        let game = json!({"game_id": "g1", "name": "Game"});
        let sdir = state_dir_for(&game, &data_parent).expect("state dir");
        let gen_dir = sdir.join(GENERATIONS_DIRNAME);
        let moments = sdir.join(MOMENTS_DIRNAME);
        fs::create_dir_all(&gen_dir).unwrap();
        fs::create_dir_all(&moments).unwrap();
        let generation = gen_dir.join("capture-1.state");
        fs::write(&generation, vec![b'x'; 4096]).unwrap();
        fs::write(sdir.join(STATE_META), b"{ truncated").unwrap();
        let kept = moments.join("moment.state");
        fs::write(&kept, b"moment").unwrap();

        assert!(discard_resume_state(&game, &data_parent).expect("discarded"));
        assert!(!generation.exists(), "generation must not be orphaned");
        assert!(!sdir.join(STATE_META).exists());
        assert!(kept.exists(), "moments/ must never be touched");
        let _ = fs::remove_dir_all(&root);
    }

    /// PP-267: trimming the last dotted segment turned a dotted ROM name into a
    /// different title, so the emulator's screenshot was never found.
    #[test]
    fn a_dotted_rom_name_keeps_its_full_thumbnail_name() {
        assert_eq!(
            state_stem("Super.Mario.World.state.auto"),
            "Super.Mario.World"
        );
        assert_eq!(state_stem("Super.Mario.World.state"), "Super.Mario.World");
        assert_eq!(state_stem("auto.sta"), "auto");
        let names = thumbnail_candidate_names(Path::new("/sdir/Super.Mario.World.state.auto"));
        assert!(
            names.contains(&"Super.Mario.World.png".to_owned()),
            "{names:?}"
        );
        // MAME writes the thumbnail beside its per-machine state file.
        let mame = thumbnail_candidate_names(Path::new("/sdir/pacman/auto.sta"));
        assert!(mame.contains(&"pacman/auto.sta.png".to_owned()), "{mame:?}");
    }

    /// PP-267: the fallback copied any absolute path a game record carried.
    #[test]
    fn thumbnail_fallbacks_stay_inside_the_library() {
        let root = std::env::temp_dir().join(format!(
            "openbox-pp267-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = fs::remove_dir_all(&root);
        let data_parent = root.join("data");
        fs::create_dir_all(data_parent.join("media")).unwrap();
        let inside = data_parent.join("media").join("cover.png");
        fs::write(&inside, b"png").unwrap();
        let outside = root.join("outside.png");
        fs::write(&outside, b"png").unwrap();

        let game = json!({"cover": inside.to_string_lossy()});
        assert!(approved_thumbnail_source(&game, "cover", &data_parent).is_some());

        let escaped = json!({"cover": outside.to_string_lossy()});
        assert!(approved_thumbnail_source(&escaped, "cover", &data_parent).is_none());

        let non_image = json!({"cover": "/etc/hosts"});
        assert!(approved_thumbnail_source(&non_image, "cover", &data_parent).is_none());
        let _ = fs::remove_dir_all(&root);
    }
}
