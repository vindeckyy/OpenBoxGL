//! Launch Doctor: validate launch readiness without spawning.
//! Mirrors `pkg/parity/parity_launch_doctor.py`.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;

use openbox_core::ApiError;
use openbox_platform::{
    IS_LINUX, IS_MACOS, expand_user, flatpak_app_installed, resolve_native_executable,
    run_command_timeout, safe_identifier, which,
};
use serde_json::{Map, Value, json};
use sha1::{Digest, Sha1};

use crate::defs::{
    Adapter, adapter_executable, apply_core_override, detect_adapter_for_platform, find_adapter,
    flatpak_core_path, resolve_launch, resolved_startup_args,
};
use crate::tokens::find_invalid_tokens;

fn make_check(
    code: &str,
    severity: &str,
    message: impl Into<String>,
    fix_action: Option<Value>,
) -> Value {
    let msg = message.into();
    let mut obj = json!({
        "code": code,
        "severity": severity,
        "message": msg,
        "remediations": [],
    });
    if let Some(fix) = fix_action {
        obj["fix_action"] = fix;
    } else if severity == "error" {
        obj["fix_action"] = json!({
            "kind": "explain_token",
            "label": "Check launch configuration",
            "payload": {"invalid_tokens": [], "template": msg},
        });
    }
    obj
}

pub fn derive_status(checks: &[Value]) -> &'static str {
    if checks
        .iter()
        .any(|c| c.get("severity").and_then(Value::as_str) == Some("error"))
    {
        "blocked"
    } else if checks
        .iter()
        .any(|c| c.get("severity").and_then(Value::as_str) == Some("warning"))
    {
        "warning"
    } else {
        "ready"
    }
}

// `flatpak info --show-permissions` prints an INI block whose `[Context]` group
// holds one semicolon-delimited `filesystems=` list, for example
// `filesystems=host-os;xdg-download;!/mnt/private;/mnt/roms:ro;`. The plural key
// is what Flatpak actually emits; the singular spelling only shows up in
// hand-written fragments and is accepted so those keep working.
const FLATPAK_FS_KEYS: [&str; 2] = ["filesystems=", "filesystem="];
const FLATPAK_FS_SUFFIXES: [&str; 3] = [":ro", ":rw", ":create"];
/// Named grants that cover fixed host roots instead of a single directory.
const FLATPAK_FS_FIXED_ROOTS: [(&str, &[&str]); 2] = [
    (
        "host-os",
        &["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64"],
    ),
    ("host-etc", &["/etc"]),
];
/// `xdg-*` tokens name a standard user directory under home.
const FLATPAK_FS_XDG_DIRS: [(&str, &str); 10] = [
    ("xdg-desktop", "Desktop"),
    ("xdg-documents", "Documents"),
    ("xdg-download", "Downloads"),
    ("xdg-music", "Music"),
    ("xdg-pictures", "Pictures"),
    ("xdg-public-share", "Public"),
    ("xdg-templates", "Templates"),
    ("xdg-videos", "Videos"),
    ("xdg-config", ".config"),
    ("xdg-cache", ".cache"),
];

fn canonical_or_self(path: &Path) -> PathBuf {
    std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf())
}

fn home_or_root() -> PathBuf {
    openbox_platform::home_dir().unwrap_or_else(|| PathBuf::from("/"))
}

/// Map one `filesystems=` entry to the host roots it covers.
fn flatpak_fs_entry_roots(entry: &str, home: &Path) -> Vec<PathBuf> {
    match entry {
        "host" => return vec![PathBuf::from("/")],
        "home" => return vec![home.to_path_buf()],
        "xdg-data" => return vec![home.join(".local/share")],
        _ => {}
    }
    if let Some((_, roots)) = FLATPAK_FS_FIXED_ROOTS
        .iter()
        .find(|(name, _)| *name == entry)
    {
        return roots.iter().map(PathBuf::from).collect();
    }
    if let Some((_, dir)) = FLATPAK_FS_XDG_DIRS.iter().find(|(name, _)| *name == entry) {
        return vec![home.join(dir)];
    }
    if let Some(name) = entry.strip_prefix("xdg-run/") {
        let name = name.trim_matches('/');
        if name.is_empty() {
            return Vec::new();
        }
        // `xdg-run/*` names a runtime socket, never a ROM, so an unset
        // XDG_RUNTIME_DIR simply resolves to no roots.
        return std::env::var_os("XDG_RUNTIME_DIR")
            .map(|dir| vec![PathBuf::from(dir).join(name)])
            .unwrap_or_default();
    }
    if entry.starts_with('/') || entry.starts_with('~') {
        return vec![canonical_or_self(&expand_user(Path::new(entry)))];
    }
    // Flatpak resolves relative entries (including ``home-roms``) against home.
    vec![canonical_or_self(&home.join(entry))]
}

/// Parse a permission listing into `(allow, root)` rules.
fn flatpak_fs_rules(perms: &str, home: &Path) -> Vec<(bool, PathBuf)> {
    let mut rules = Vec::new();
    for line in perms.lines() {
        let text = line.trim();
        let Some(value) = FLATPAK_FS_KEYS
            .iter()
            .find_map(|key| text.strip_prefix(key))
        else {
            continue;
        };
        for token in value.split(';') {
            let mut entry = token.trim();
            if entry.is_empty() {
                continue;
            }
            let allow = !entry.starts_with('!');
            if !allow {
                entry = entry[1..].trim();
            }
            if let Some(suffix) = FLATPAK_FS_SUFFIXES
                .iter()
                .find(|suffix| entry.ends_with(*suffix))
            {
                entry = &entry[..entry.len() - suffix.len()];
            }
            if entry.is_empty() {
                continue;
            }
            for root in flatpak_fs_entry_roots(entry, home) {
                rules.push((allow, root));
            }
        }
    }
    rules
}

/// Whether `perms` lets the sandbox read `rom_path`.
///
/// Flatpak applies the longest matching `filesystems=` entry and a `!` entry
/// revokes what its positive counterpart granted, so the most specific rule
/// decides and a revocation wins a tie.
fn flatpak_fs_granted_in(perms: &str, rom_path: &Path, home: &Path) -> bool {
    let target = canonical_or_self(&expand_user(rom_path));
    let mut best_depth: Option<usize> = None;
    let mut granted = false;
    for (allow, root) in flatpak_fs_rules(perms, home) {
        if target != root && !target.starts_with(&root) {
            continue;
        }
        let depth = root.components().count();
        if best_depth.is_none_or(|best| depth > best || (depth == best && !allow)) {
            best_depth = Some(depth);
            granted = allow;
        }
    }
    best_depth.is_some() && granted
}

fn flatpak_fs_granted(perms: &str, rom_path: &Path) -> bool {
    flatpak_fs_granted_in(perms, rom_path, &home_or_root())
}

/// Memoized `which` / `flatpak` probes for one audit or preflight pass.
///
/// The Doctor shells out to `flatpak info` (and `flatpak info --show-permissions`)
/// per game. Caching the *subprocess result* per argv keeps the per-ROM
/// filesystem-grant decision — which only needs the cached permission text — while
/// a 5,000-game audit drops from tens of thousands of spawns to a few dozen, like
/// Python's `ProbeCache` (RH-125).
#[derive(Default)]
pub struct ProbeCache {
    which: HashMap<String, Option<PathBuf>>,
    native_exe: HashMap<String, Option<String>>,
    flatpak_installed: HashMap<String, bool>,
    flatpak_permissions: HashMap<String, Option<String>>,
}

impl ProbeCache {
    pub fn new() -> Self {
        Self::default()
    }

    fn flatpak_bin(&mut self) -> Option<PathBuf> {
        if let Some(hit) = self.which.get("flatpak") {
            return hit.clone();
        }
        let found = which("flatpak");
        self.which.insert("flatpak".to_owned(), found.clone());
        found
    }

    fn native_executable(&mut self, name: &str) -> Option<String> {
        if let Some(hit) = self.native_exe.get(name) {
            return hit.clone();
        }
        let found = resolve_native_executable(name);
        self.native_exe.insert(name.to_owned(), found.clone());
        found
    }

    fn installed(&mut self, app_id: &str) -> bool {
        if let Some(hit) = self.flatpak_installed.get(app_id) {
            return *hit;
        }
        let installed = flatpak_app_installed(app_id);
        self.flatpak_installed.insert(app_id.to_owned(), installed);
        installed
    }

    /// `flatpak info --show-permissions <app_id>` output, or `None` when the probe
    /// failed. `Some(None)` means "the command ran but produced no usable text".
    fn permissions(&mut self, app_id: &str) -> Option<String> {
        if let Some(hit) = self.flatpak_permissions.get(app_id) {
            return hit.clone();
        }
        let text = match self.flatpak_bin() {
            Some(fp) => {
                let mut cmd = Command::new(fp);
                cmd.args(["info", "--show-permissions", app_id]);
                match run_command_timeout(cmd, std::time::Duration::from_secs(5), 256 * 1024) {
                    Ok(out) if out.status.success() => {
                        Some(String::from_utf8_lossy(&out.stdout).into_owned())
                    }
                    _ => None,
                }
            }
            None => None,
        };
        self.flatpak_permissions
            .insert(app_id.to_owned(), text.clone());
        text
    }

    fn flatpak_fs_allowed(&mut self, app_id: &str, rom_path: &Path) -> bool {
        if !IS_LINUX || app_id.is_empty() {
            return true;
        }
        if self.flatpak_bin().is_none() {
            return true;
        }
        match self.permissions(app_id) {
            // An unreadable permission listing is treated as "not allowed", the
            // safe direction: it can block a launch, never enable one.
            None => false,
            Some(perms) => flatpak_fs_granted(&perms, rom_path),
        }
    }
}

/// `{EmulatorDir}` names the installed emulator's folder; RetroArch ships its
/// cores beside the executable on Windows, so defs spell them that way.
const EMULATOR_DIR_TOKEN: &str = "{EmulatorDir}";

/// Resolve a configured core path against the installed emulator.
///
/// Mirrors `parity_launch_doctor._resolve_core_path`: `{EmulatorDir}` expands
/// against the resolved executable, an absolute path stands as written, and a bare
/// core filename is resolved by the emulator itself so nothing is checked. The
/// previous `starts_with('/')` test silently skipped every Windows core (RH-127).
fn resolve_core_path(core: &str, emulator_path: &str) -> Option<String> {
    if let Some(rest) = core.strip_prefix(EMULATOR_DIR_TOKEN) {
        if emulator_path.is_empty() {
            return None;
        }
        let parent = Path::new(emulator_path).parent()?;
        return Some(format!("{}{rest}", parent.to_string_lossy()));
    }
    // A leading `/` is absolute in the definition's own terms even on
    // Windows, where Path::is_absolute also demands a drive or UNC prefix.
    if core.starts_with('/') || core.starts_with('\\') || Path::new(core).is_absolute() {
        return Some(core.to_owned());
    }
    None
}

/// Warn when an installed BIOS file's SHA-1 does not match the definition.
fn bios_sha1_drift(adapter: &Adapter) -> Option<Value> {
    let bios = adapter.bios_path.as_deref()?.trim();
    let expected = adapter.bios_sha1.as_deref()?.trim().to_ascii_lowercase();
    if bios.is_empty() || expected.is_empty() {
        return None;
    }
    let path = expand_user(Path::new(bios));
    if !path.is_file() {
        return None;
    }
    let mut file = std::fs::File::open(&path).ok()?;
    let mut hasher = Sha1::new();
    std::io::copy(&mut file, &mut hasher).ok()?;
    let actual = hex::encode(hasher.finalize());
    if actual == expected {
        return None;
    }
    Some(make_check(
        "BIOS_SHA1_DRIFT",
        "warning",
        format!(
            "BIOS hash mismatch: expected {}..., got {}...",
            &expected[..expected.len().min(12)],
            &actual[..actual.len().min(12)]
        ),
        Some(json!({
            "kind": "reveal_bios_path",
            "label": "Show BIOS folder",
            "payload": {"path": path.to_string_lossy(), "name": "BIOS"},
        })),
    ))
}

pub fn run_preflight_checks(
    game: &Value,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_dir: &Path,
    deep: bool,
    probes: &mut ProbeCache,
) -> (Vec<Value>, Value) {
    let mut checks = Vec::new();
    let path_str = game
        .get("path")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let platform = game
        .get("platform")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let game_launch = game
        .get("launch")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");

    let mut resolved = json!({
        "emulator_id": null,
        "adapter_id": null,
        "argv_preview": [],
        "cwd": null,
        "precedence": 5,
    });

    if !game_launch.is_empty() {
        let bad = find_invalid_tokens(game_launch);
        if !bad.is_empty() {
            checks.push(make_check(
                "INVALID_TOKEN",
                "error",
                format!(
                    "Custom launch command contains unknown token(s): {}",
                    bad.join(", ")
                ),
                Some(json!({
                    "kind": "explain_token",
                    "label": format!("Unknown token: {}", bad.join(", ")),
                    "payload": {"invalid_tokens": bad, "template": game_launch},
                })),
            ));
        }
    }

    if path_str.is_empty() {
        if game
            .get("manual_entry")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            checks.push(make_check(
                "SHELF_ENTRY",
                "info",
                "This shelf entry has no local launch path yet.",
                Some(json!({
                    "kind": "reveal_bios_path",
                    "label": "Show BIOS folder",
                    "payload": {"path": "", "name": ""},
                })),
            ));
            return (checks, resolved);
        }
        checks.push(make_check(
            "PATH_MISSING",
            "error",
            "Game path is missing.",
            Some(json!({
                "kind": "reveal_bios_path",
                "label": "Show BIOS folder",
                "payload": {"path": "", "name": ""},
            })),
        ));
        return (checks, resolved);
    }

    let rom_path = expand_user(Path::new(path_str));
    if !rom_path.exists() {
        checks.push(make_check(
            "PATH_MISSING",
            "error",
            "Game path does not exist.",
            Some(json!({
                "kind": "reveal_bios_path",
                "label": "Show BIOS folder",
                "payload": {"path": path_str, "name": ""},
            })),
        ));
        return (checks, resolved);
    }
    if !rom_path.is_file() {
        checks.push(make_check(
            "PATH_WRONG_TYPE",
            "error",
            "Game path is not a file.",
            Some(json!({
                "kind": "reveal_bios_path",
                "label": "Show BIOS folder",
                "payload": {"path": path_str, "name": ""},
            })),
        ));
        return (checks, resolved);
    }

    let aid = game
        .get("emulator_adapter_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let eid = game
        .get("emulator_id")
        .and_then(Value::as_str)
        .unwrap_or("");
    let adapter = find_adapter(adapters, aid, eid)
        .or_else(|| detect_adapter_for_platform(adapters, platform))
        .or_else(|| adapters.iter().find(|a| a.platform == platform));

    // The plan decides the argv. When a custom launch command or a platform profile
    // wins, this adapter is never used, so its installation must not block the game
    // (RH-127). Resolved once here and reused for the argv preview below.
    let plan = resolve_launch(game, profiles, adapters, data_dir, None).ok();
    let adapter_is_used = plan
        .as_ref()
        .is_none_or(|p| !matches!(p.precedence, "game_launch" | "platform_profile"));

    if let Some(a) = adapter {
        let eff = apply_core_override(a, game);
        resolved["emulator_id"] = Value::String(eff.emulator_id.clone());
        resolved["adapter_id"] = Value::String(eff.adapter_id.clone());

        let native_exe = adapter_executable(&eff);
        let resolved_native = if native_exe.is_empty() {
            None
        } else {
            probes.native_executable(&native_exe)
        };
        let macos_build_missing = IS_MACOS && eff.native_exe_macos.as_deref() == Some("");
        let fp_id = if IS_LINUX {
            eff.flatpak_app_id.as_deref().unwrap_or("")
        } else {
            ""
        };
        let mut install_mode = "";
        if resolved_native.is_some() {
            install_mode = "native";
        } else if !fp_id.is_empty() && probes.installed(fp_id) {
            install_mode = "flatpak";
        } else if !adapter_is_used {
            // A custom launch command or platform profile decides the argv, so an
            // uninstalled default adapter is not a launch blocker (RH-127).
        } else if macos_build_missing {
            checks.push(make_check(
                "NATIVE_EXE_MISSING",
                "error",
                "This emulator has no macOS build.",
                Some(json!({
                    "kind": "pick_core",
                    "label": "Choose emulator / core",
                    "payload": {"platforms": if platform.is_empty() { vec![] } else { vec![platform] }},
                })),
            ));
        } else if !native_exe.is_empty() || !fp_id.is_empty() {
            let code = if !fp_id.is_empty() && native_exe.is_empty() {
                "FLATPAK_NOT_INSTALLED"
            } else {
                "NATIVE_EXE_MISSING"
            };
            checks.push(make_check(
                code,
                "error",
                "Emulator is not installed.",
                Some(json!({
                    "kind": "flatpak_install",
                    "label": "Install Flatpak emulator",
                    "payload": {
                        "app_id": fp_id,
                        "native_exe": native_exe,
                    },
                })),
            ));
        }

        if install_mode == "flatpak"
            && !fp_id.is_empty()
            && rom_path.exists()
            && !probes.flatpak_fs_allowed(fp_id, &rom_path)
        {
            let folder = rom_path
                .parent()
                .map(|p| p.to_string_lossy().into_owned())
                .unwrap_or_default();
            checks.push(make_check(
                "FLATPAK_FS_DENIED",
                "error",
                "Flatpak emulator cannot access the game path.",
                Some(json!({
                    "kind": "flatpak_grant",
                    "label": "Grant Flatpak access to this folder",
                    "payload": {"app_id": fp_id, "path": folder},
                })),
            ));
        }

        // Check RetroArch core presence when adapter specifies -L <core>. The
        // adapter's startup args are only used when the adapter builds the argv.
        let startup = resolved_startup_args(&eff);
        if adapter_is_used {
            for idx in 0..startup.len().saturating_sub(1) {
                if startup[idx] != "-L" {
                    continue;
                }
                let raw_core = &startup[idx + 1];
                let resolved_core = if install_mode == "flatpak" {
                    // The sandbox loads cores from the user's app config directory.
                    Some(flatpak_core_path(raw_core, &["flatpak".to_owned()]))
                } else {
                    resolve_core_path(raw_core, resolved_native.as_deref().unwrap_or(""))
                };
                let Some(core) = resolved_core else {
                    continue;
                };
                if !Path::new(&core).is_file() {
                    checks.push(make_check(
                        "RETROARCH_CORE_MISSING",
                        "error",
                        "RetroArch core is missing.",
                        Some(json!({
                            "kind": "pick_core",
                            "label": "Choose emulator / core",
                            "payload": {"adapter_id": eff.adapter_id, "core": raw_core},
                        })),
                    ));
                    break;
                }
            }
        }

        if deep {
            if let Some(bios) = &eff.bios_path
                && !expand_user(Path::new(bios)).exists()
            {
                checks.push(make_check(
                    "BIOS_MISSING",
                    "warning",
                    format!("BIOS path missing for {}.", eff.label),
                    Some(json!({
                        "kind": "reveal_bios_path",
                        "label": "Show BIOS folder",
                        "payload": {"path": bios, "name": eff.label},
                    })),
                ));
            }
            if let Some(fw) = &eff.firmware_path
                && !expand_user(Path::new(fw)).exists()
            {
                checks.push(make_check(
                    "FIRMWARE_MISSING",
                    "warning",
                    format!("Firmware missing for {}.", eff.label),
                    Some(json!({
                        "kind": "reveal_bios_path",
                        "label": "Show firmware folder",
                        "payload": {"path": fw, "name": eff.label},
                    })),
                ));
            }
            // A BIOS that exists but is the wrong dump boots to a black screen, so
            // `deep` also verifies the declared SHA-1 (RH-127).
            if let Some(drift) = bios_sha1_drift(&eff) {
                checks.push(drift);
            }
        }
    }

    // Warning gaps (mirrors parity_launch_doctor._warning_gaps)
    let has_save_paths = game
        .get("save_paths")
        .is_some_and(|v| v.as_array().is_some_and(|a| !a.is_empty()));
    if !has_save_paths {
        checks.push(make_check(
            "SAVE_GAP",
            "warning",
            "No save paths configured.",
            None,
        ));
    }
    let has_media = game
        .get("cover")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty())
        || game
            .get("screenshots")
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty());
    if !has_media {
        checks.push(make_check(
            "MEDIA_GAP",
            "warning",
            "No cover art or screenshots configured.",
            None,
        ));
    }
    let has_documents = game
        .get("documents")
        .is_some_and(|v| v.as_array().is_some_and(|a| !a.is_empty()));
    if !has_documents {
        checks.push(make_check(
            "DOCUMENT_GAP",
            "warning",
            "No documents configured.",
            None,
        ));
    }

    if rom_path.exists()
        && let Some(plan) = plan
    {
        resolved["argv_preview"] = Value::Array(plan.args.into_iter().map(Value::String).collect());
        resolved["cwd"] = Value::String(plan.cwd);
        resolved["precedence"] = Value::from(match plan.precedence {
            "game_launch" => 1,
            "game_adapter" => 2,
            "platform_profile" => 3,
            "registry_adapter" => 4,
            _ => 5,
        });
    }

    (checks, resolved)
}

/// Batch cap matching `preflight_batch`'s `1..=200` identity limit.
pub const MAX_BATCH_ITEMS: usize = 200;

/// Fields a candidate identity must carry, mirroring `_parse_identity`.
const CANDIDATE_FIELDS: [&str; 7] = [
    "candidate_id",
    "preview_id",
    "path",
    "platform",
    "emulator_id",
    "adapter_id",
    "archive_member",
];

/// Check that `preview_id` names a live import preview in `<data_dir>/previews`.
///
/// Without this, a candidate identity was taken at face value: any caller could
/// assert a path, platform and adapter and have the Doctor report readiness for a
/// game that never came from an import preview (RH-126).
fn validate_candidate_preview(data_dir: &Path, preview_id: &str) -> Result<(), ApiError> {
    let trimmed = preview_id.trim();
    if trimmed.is_empty() {
        return Err(ApiError::preview_not_found(
            "preview_id is required for candidate identities.",
        ));
    }
    let name = safe_identifier(trimmed, "preview_id")
        .map_err(|_| ApiError::preview_not_found("Preview not found."))?;
    let Ok(path) =
        openbox_platform::contained_path(&data_dir.join("previews"), &[&format!("{name}.json")])
    else {
        return Err(ApiError::preview_not_found("Preview not found."));
    };
    if !path.is_file() {
        return Err(ApiError::preview_not_found("Preview not found."));
    }
    let Ok(text) = std::fs::read_to_string(&path) else {
        return Err(ApiError::preview_not_found("Preview not found."));
    };
    let Ok(preview) = serde_json::from_str::<Value>(&text) else {
        return Err(ApiError::preview_not_found("Preview not found."));
    };
    let expires_at = preview
        .get("expires_at")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !expires_at.is_empty()
        && let Ok(parsed) = expires_at.parse::<jiff::Timestamp>()
        && parsed < jiff::Timestamp::now()
    {
        return Err(ApiError::preview_expired("Preview has expired."));
    }
    Ok(())
}

pub fn preflight_single(
    payload: &Map<String, Value>,
    state: &Value,
    adapters: &[Adapter],
    data_dir: &Path,
) -> Result<Value, ApiError> {
    preflight_single_with(payload, state, adapters, data_dir, &mut ProbeCache::new())
}

/// `preflight_single` sharing one probe cache — the batch route probes each
/// executable and Flatpak app once for the whole request (RH-125).
pub fn preflight_single_with(
    payload: &Map<String, Value>,
    state: &Value,
    adapters: &[Adapter],
    data_dir: &Path,
    probes: &mut ProbeCache,
) -> Result<Value, ApiError> {
    let game_id = payload
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let candidate = payload.get("candidate").and_then(Value::as_object);
    if game_id.is_some() == candidate.is_some() {
        return Err(ApiError::bad_request(
            "Provide exactly one of game_id or candidate.",
        ));
    }
    let profiles = state
        .get("profiles")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let deep = payload
        .get("deep")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let (game, out_gid, out_cid) = if let Some(gid) = game_id {
        let found = state
            .get("games")
            .and_then(Value::as_array)
            .and_then(|arr| {
                arr.iter()
                    .find(|g| g.get("game_id").and_then(Value::as_str) == Some(gid))
            })
            .cloned()
            .ok_or_else(|| ApiError::game_not_found("Game not found"))?;
        (found, Value::String(gid.to_owned()), Value::Null)
    } else {
        let Some(cand) = candidate else {
            return Err(ApiError::bad_request(
                "A game_id or candidate object is required.",
            ));
        };
        let missing: Vec<&str> = CANDIDATE_FIELDS
            .iter()
            .copied()
            .filter(|key| !cand.contains_key(*key))
            .collect();
        if !missing.is_empty() {
            return Err(ApiError::bad_request(format!(
                "Candidate is missing required fields: {}.",
                missing.join(", ")
            )));
        }
        validate_candidate_preview(
            data_dir,
            cand.get("preview_id").and_then(Value::as_str).unwrap_or(""),
        )?;
        let path = cand.get("path").and_then(Value::as_str).unwrap_or("");
        let cid = cand
            .get("candidate_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let g = json!({
            "name": Path::new(path).file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_else(|| "Candidate".to_owned()),
            "path": path,
            "platform": cand.get("platform").cloned().unwrap_or(Value::Null),
            "emulator_id": cand.get("emulator_id").cloned().unwrap_or(Value::Null),
            "emulator_adapter_id": cand.get("adapter_id").cloned().unwrap_or(Value::Null),
            "archive_member": cand.get("archive_member").cloned().unwrap_or(Value::Null),
        });
        (g, Value::Null, Value::String(cid.to_owned()))
    };

    let (checks, resolved) =
        run_preflight_checks(&game, &profiles, adapters, data_dir, deep, probes);
    let status = derive_status(&checks);
    Ok(json!({
        "status": status,
        "game_id": out_gid,
        "candidate_id": out_cid,
        "resolved": resolved,
        "checks": checks,
    }))
}

/// The platform a batch row counts under.
///
/// Python reads `candidate.platform` for a candidate identity and otherwise looks
/// the game up by id, so a plain `{"game_id": …}` item still lands in its own
/// platform bucket instead of `"Other"` (RH-126).
fn resolved_platform(req_obj: &Map<String, Value>, res: &Value, state: &Value) -> Option<String> {
    let text = |value: Option<&Value>| {
        value
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
    };
    if let Some(cand) = req_obj.get("candidate").and_then(Value::as_object) {
        return text(cand.get("platform"));
    }
    let gid = res
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())?;
    state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|arr| {
            arr.iter()
                .find(|g| g.get("game_id").and_then(Value::as_str) == Some(gid))
        })
        .and_then(|g| text(g.get("platform")))
}

pub fn preflight_batch(
    payload: &Map<String, Value>,
    state: &Value,
    adapters: &[Adapter],
    data_dir: &Path,
) -> Result<Value, ApiError> {
    let items = payload
        .get("items")
        .or_else(|| payload.get("game_ids"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    // Python rejects anything outside 1..=200 before doing any work; without the cap
    // a single request could drive an unbounded fan-out of probes (RH-126).
    if items.is_empty() || items.len() > MAX_BATCH_ITEMS {
        return Err(ApiError::bad_request(format!(
            "items must contain between 1 and {MAX_BATCH_ITEMS} identities."
        )));
    }
    let deep = payload
        .get("deep")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let mut results = Vec::with_capacity(items.len());
    let mut ready = 0usize;
    let mut warning = 0usize;
    let mut blocked = 0usize;
    // Python returns a list of rows in first-seen order; the frontend maps over
    // it, so the order is kept here too.
    let mut by_platform: Vec<(String, [usize; 3])> = Vec::new();
    // One probe cache for the whole batch: every item shares the same adapters.
    let mut probes = ProbeCache::new();

    for item in items {
        let mut req_obj = if let Some(s) = item.as_str() {
            let mut m = Map::new();
            m.insert("game_id".into(), Value::String(s.to_owned()));
            m
        } else if let Some(obj) = item.as_object() {
            obj.clone()
        } else {
            continue;
        };
        // A top-level `deep` applies to every item; an item may still opt out.
        if !req_obj.contains_key("deep") && payload.contains_key("deep") {
            req_obj.insert("deep".into(), Value::Bool(deep));
        }
        // A missing game is reported as its own failing row instead of vanishing
        // from the batch, so the caller's totals still add up (RH-126).
        let res = match preflight_single_with(&req_obj, state, adapters, data_dir, &mut probes) {
            Ok(res) => res,
            Err(err) => {
                json!({
                    "status": "blocked",
                    "game_id": req_obj.get("game_id").cloned().unwrap_or(Value::Null),
                    "candidate_id": Value::Null,
                    "resolved": {
                        "emulator_id": null,
                        "adapter_id": null,
                        "argv_preview": [],
                        "cwd": null,
                        "precedence": 5,
                    },
                    "checks": [json!({
                        "code": err.code,
                        "severity": "error",
                        "message": err.message,
                        "remediations": [],
                    })],
                })
            }
        };
        let st = res["status"].as_str().unwrap_or("ready");
        let idx = match st {
            "blocked" => {
                blocked += 1;
                2
            }
            "warning" => {
                warning += 1;
                1
            }
            _ => {
                ready += 1;
                0
            }
        };
        // The platform comes from the resolved game/candidate, not from the request
        // object: batch items are ids, so reading `platform` off the item bucketed the
        // whole library under "Other" (RH-126).
        let plat = resolved_platform(&req_obj, &res, state).unwrap_or_else(|| "Other".to_owned());
        match by_platform.iter_mut().find(|(name, _)| name == &plat) {
            Some((_, counts)) => counts[idx] += 1,
            None => {
                let mut counts = [0usize; 3];
                counts[idx] = 1;
                by_platform.push((plat, counts));
            }
        }
        results.push(res);
    }

    let by_platform: Vec<Value> = by_platform
        .into_iter()
        .map(|(platform, counts)| {
            json!({
                "platform": platform,
                "ready": counts[0],
                "warning": counts[1],
                "blocked": counts[2],
                "total": counts[0] + counts[1] + counts[2],
            })
        })
        .collect();
    Ok(json!({
        "totals": {"ready": ready, "warning": warning, "blocked": blocked},
        "by_platform": by_platform,
        "results": results,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    // PP-25: `flatpak info --show-permissions` prints `[Context]` with a
    // semicolon-delimited `filesystems=` list, so the parser must read the
    // plural key and match whole tokens instead of substrings.
    fn granted(perms: &str, rom: &str, home: &str) -> bool {
        flatpak_fs_granted_in(perms, Path::new(rom), Path::new(home))
    }

    #[test]
    fn flatpak_fs_reads_the_plural_key_with_a_trailing_semicolon() {
        assert!(granted(
            "[Context]\nfilesystems=host;\n",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
        assert!(!granted(
            "[Context]\nshared=network;\nsockets=x11;\n",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
    }

    #[test]
    fn flatpak_fs_matches_home_as_an_exact_token() {
        // `filesystems=home-roms:ro` grants $HOME/home-roms, never all of home.
        assert!(!granted(
            "[Context]\nfilesystems=home-roms:ro;\n",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
        assert!(!granted(
            "[Context]\nfilesystems=home-roms:ro;\n",
            "/home/player/roms/game.nes",
            "/home/player"
        ));
        assert!(granted(
            "[Context]\nfilesystems=home;\n",
            "/home/player/roms/game.nes",
            "/home/player"
        ));
    }

    #[test]
    fn flatpak_fs_matches_absolute_grants_by_containment() {
        assert!(granted(
            "filesystems=home;xdg-download;/mnt/roms:ro;",
            "/mnt/roms/sub/game.nes",
            "/home/player"
        ));
        assert!(!granted(
            "filesystems=home;xdg-download;/mnt/roms:ro;",
            "/mnt/other/game.nes",
            "/home/player"
        ));
    }

    #[test]
    fn flatpak_fs_lets_a_specific_revocation_win() {
        assert!(!granted(
            "filesystems=host;!home;",
            "/home/player/roms/game.nes",
            "/home/player"
        ));
        // Outside the revoked directory the broad grant still applies.
        assert!(granted(
            "filesystems=host;!home;",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
        // An explicit path grant nested inside the revoked home still works.
        assert!(granted(
            "filesystems=host;!home;/home/player/roms:ro;",
            "/home/player/roms/game.nes",
            "/home/player"
        ));
    }

    #[test]
    fn flatpak_fs_resolves_named_tokens_and_suffixes() {
        assert!(granted(
            "filesystems=host-os;",
            "/usr/lib/libretro/core.so",
            "/home/player"
        ));
        assert!(!granted(
            "filesystems=host-os;",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
        assert!(granted(
            "filesystems=xdg-download;",
            "/home/player/Downloads/game.nes",
            "/home/player"
        ));
        assert!(!granted(
            "filesystems=xdg-download;",
            "/home/player/Documents/game.nes",
            "/home/player"
        ));
        assert!(granted(
            "filesystems=/mnt/roms:create;",
            "/mnt/roms/game.nes",
            "/home/player"
        ));
    }

    /// Write a live import preview and return its id, so a candidate identity is
    /// accepted the way the real import flow hands it over.
    fn write_preview(data_dir: &Path, preview_id: &str) -> String {
        let dir = data_dir.join("previews");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join(format!("{preview_id}.json")),
            serde_json::to_string(&json!({
                "preview_id": preview_id,
                "expires_at": "2999-01-01T00:00:00Z",
                "items": [],
            }))
            .unwrap(),
        )
        .unwrap();
        preview_id.to_owned()
    }

    fn candidate_item(rom: &Path, candidate_id: &str, platform: &str, preview_id: &str) -> Value {
        json!({
            "game_id": null,
            "candidate": {
                "candidate_id": candidate_id,
                "preview_id": preview_id,
                "path": rom.to_string_lossy(),
                "platform": platform,
                "emulator_id": null,
                "adapter_id": null,
                "archive_member": null,
            },
        })
    }

    fn assert_rows_agree(row: &Value) {
        let sum = row["ready"].as_u64().unwrap()
            + row["warning"].as_u64().unwrap()
            + row["blocked"].as_u64().unwrap();
        assert_eq!(row["total"].as_u64().unwrap(), sum, "{row}");
    }

    #[test]
    fn preflight_batch_enforces_python_identity_limits() {
        let dir = tempfile::tempdir().unwrap();
        let state = json!({"games": [], "profiles": {}});
        // Empty and oversized batches are rejected before any probing, like Python's
        // `items must contain between 1 and 200 identities` (RH-126).
        let empty = json!({"items": []});
        let err = preflight_batch(empty.as_object().unwrap(), &state, &[], dir.path()).unwrap_err();
        assert_eq!(err.status, 400);
        assert!(err.message.contains("1 and 200"), "{}", err.message);

        let too_many = json!({
            "items": (0..201).map(|i| json!(format!("g-{i}"))).collect::<Vec<_>>(),
        });
        let err =
            preflight_batch(too_many.as_object().unwrap(), &state, &[], dir.path()).unwrap_err();
        assert_eq!(err.status, 400);
        assert!(err.message.contains("1 and 200"), "{}", err.message);
    }

    #[test]
    fn preflight_batch_reports_a_missing_game_instead_of_dropping_it() {
        let dir = tempfile::tempdir().unwrap();
        let state = json!({"games": [], "profiles": {}});
        let payload = json!({"items": ["gone-1"]});
        let report =
            preflight_batch(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap();
        let results = report["results"].as_array().unwrap();
        assert_eq!(results.len(), 1, "a missing game must still produce a row");
        assert_eq!(results[0]["game_id"], json!("gone-1"));
        assert_eq!(results[0]["status"], json!("blocked"));
        assert_eq!(results[0]["checks"][0]["code"], json!("GAME_NOT_FOUND"));
        assert_eq!(report["totals"]["blocked"], json!(1));
    }

    #[test]
    fn preflight_batch_buckets_a_game_id_item_under_its_game_platform() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("ct.sfc");
        std::fs::write(&rom, b"SNES").unwrap();
        let state = json!({
            "games": [{
                "game_id": "g-snes",
                "name": "Chrono Trigger",
                "platform": "SNES",
                "path": rom.to_string_lossy(),
            }],
            "profiles": {},
        });
        let payload = json!({"items": [{"game_id": "g-snes", "candidate": null}]});
        let report =
            preflight_batch(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap();
        let rows = report["by_platform"].as_array().unwrap();
        assert_eq!(rows.len(), 1, "{rows:?}");
        // RH-126: this used to be "Other" because `platform` was read off the item.
        assert_eq!(rows[0]["platform"], json!("SNES"));
        assert_eq!(rows[0]["total"], json!(1));
    }

    #[test]
    fn candidate_identities_require_a_live_preview() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.nes");
        std::fs::write(&rom, b"NES").unwrap();
        let state = json!({"games": [], "profiles": {}});
        let mut candidate = json!({
            "candidate_id": "cand-1",
            "preview_id": "missing-preview",
            "path": rom.to_string_lossy(),
            "platform": "NES",
            "emulator_id": null,
            "adapter_id": null,
            "archive_member": null,
        });
        let payload = json!({"game_id": null, "candidate": candidate});
        // RH-126: an unbacked preview id is refused instead of being taken on trust.
        let err =
            preflight_single(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap_err();
        assert_eq!(err.code, "PREVIEW_NOT_FOUND");

        // An expired preview is refused as well.
        let previews = dir.path().join("previews");
        std::fs::create_dir_all(&previews).unwrap();
        std::fs::write(
            previews.join("stale.json"),
            serde_json::to_string(&json!({
                "preview_id": "stale",
                "expires_at": "2000-01-01T00:00:00Z",
            }))
            .unwrap(),
        )
        .unwrap();
        candidate["preview_id"] = json!("stale");
        let payload = json!({"game_id": null, "candidate": candidate});
        let err =
            preflight_single(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap_err();
        assert_eq!(err.code, "PREVIEW_EXPIRED");

        // A missing required field is a 400 naming it.
        let partial = json!({"game_id": null, "candidate": {"candidate_id": "c"}});
        let err =
            preflight_single(partial.as_object().unwrap(), &state, &[], dir.path()).unwrap_err();
        assert_eq!(err.status, 400);
        assert!(err.message.contains("preview_id"), "{}", err.message);
    }

    #[test]
    fn a_custom_launch_does_not_require_the_default_adapter_to_be_installed() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.nes");
        std::fs::write(&rom, b"NES").unwrap();
        let adapter = Adapter {
            adapter_id: "retroarch-nes".to_owned(),
            emulator_id: "retroarch".to_owned(),
            label: "RetroArch (NES)".to_owned(),
            platform: "NES".to_owned(),
            extensions: vec!["nes".to_owned()],
            native_exe: Some("openbox-missing-retroarch-binary".to_owned()),
            startup_args: vec!["-L".to_owned(), "nes_libretro.so".to_owned()],
            ..Default::default()
        };
        let adapters = vec![adapter];
        let profiles = Map::new();

        // Without a custom command the missing emulator blocks the game.
        let game = json!({"game_id": "g1", "name": "SMB", "platform": "NES", "path": rom.to_string_lossy()});
        let (checks, _) = run_preflight_checks(
            &game,
            &profiles,
            &adapters,
            dir.path(),
            false,
            &mut ProbeCache::new(),
        );
        assert!(
            checks
                .iter()
                .any(|c| c["code"] == json!("NATIVE_EXE_MISSING"))
        );

        // A custom launch decides the argv, so the default adapter is unused (RH-127).
        let mut custom = game.clone();
        custom["launch"] = json!(format!("{} --fullscreen", rom.to_string_lossy()));
        let (checks, resolved) = run_preflight_checks(
            &custom,
            &profiles,
            &adapters,
            dir.path(),
            false,
            &mut ProbeCache::new(),
        );
        assert!(
            !checks
                .iter()
                .any(|c| c["code"] == json!("NATIVE_EXE_MISSING")),
            "{checks:?}"
        );
        assert!(
            !checks
                .iter()
                .any(|c| c["code"] == json!("RETROARCH_CORE_MISSING"))
        );
        assert_eq!(resolved["precedence"], json!(1));

        // A platform profile does the same.
        let mut profiled = game.clone();
        profiled["platform"] = json!("ProfileOnly");
        let mut profiles = Map::new();
        profiles.insert(
            "ProfileOnly".to_owned(),
            Value::String(format!("{} --warp", rom.to_string_lossy())),
        );
        let mut platform_adapter = adapters[0].clone();
        platform_adapter.platform = "ProfileOnly".to_owned();
        let (checks, _) = run_preflight_checks(
            &profiled,
            &profiles,
            &[platform_adapter],
            dir.path(),
            false,
            &mut ProbeCache::new(),
        );
        assert!(
            !checks
                .iter()
                .any(|c| c["code"] == json!("NATIVE_EXE_MISSING")),
            "{checks:?}"
        );
    }

    #[test]
    fn core_paths_expand_emulator_dir_and_accept_windows_and_absolute_forms() {
        // RH-127: `starts_with('/')` skipped every Windows core and never expanded
        // `{EmulatorDir}`.
        assert_eq!(
            resolve_core_path(
                "{EmulatorDir}\\cores\\snes9x_libretro.dll",
                "/opt/retroarch/retroarch"
            )
            .unwrap(),
            "/opt/retroarch\\cores\\snes9x_libretro.dll"
        );
        assert!(resolve_core_path("{EmulatorDir}\\cores\\x.dll", "").is_none());
        // A `\\server\\share` style core is accepted like Python's explicit
        // `core.startswith(("/", "\\\\"))`; a drive letter is absolute on Windows only.
        assert_eq!(
            resolve_core_path("\\\\server\\shared\\core.dll", "").unwrap(),
            "\\\\server\\shared\\core.dll"
        );
        assert_eq!(
            resolve_core_path("/usr/lib/libretro/snes9x_libretro.so", "").unwrap(),
            "/usr/lib/libretro/snes9x_libretro.so"
        );
        // A bare filename is the emulator's own business.
        assert!(resolve_core_path("snes9x_libretro.so", "/opt/x").is_none());
    }

    #[test]
    fn deep_preflight_reports_bios_sha1_drift() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.bin");
        std::fs::write(&rom, b"PSX").unwrap();
        let bios = dir.path().join("scph1001.bin");
        std::fs::write(&bios, b"not the right dump").unwrap();
        let adapter = Adapter {
            adapter_id: "duckstation-psx".to_owned(),
            emulator_id: "duckstation".to_owned(),
            label: "DuckStation".to_owned(),
            platform: "PlayStation".to_owned(),
            extensions: vec!["bin".to_owned()],
            bios_path: Some(bios.to_string_lossy().into_owned()),
            bios_sha1: Some("0".repeat(40)),
            ..Default::default()
        };
        let game = json!({
            "game_id": "psx",
            "name": "Crash",
            "platform": "PlayStation",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "duckstation-psx",
        });
        let (checks, _) = run_preflight_checks(
            &game,
            &Map::new(),
            std::slice::from_ref(&adapter),
            dir.path(),
            true,
            &mut ProbeCache::new(),
        );
        let drift = checks
            .iter()
            .find(|c| c["code"] == json!("BIOS_SHA1_DRIFT"))
            .expect("BIOS_SHA1_DRIFT must be reported in deep mode");
        assert_eq!(drift["severity"], json!("warning"));
        assert!(
            drift["message"]
                .as_str()
                .unwrap()
                .contains("expected 000000000000")
        );

        // A matching digest stays quiet.
        let mut hasher = Sha1::new();
        hasher.update(b"not the right dump");
        let mut ok_adapter = adapter;
        ok_adapter.bios_sha1 = Some(hex::encode(hasher.finalize()));
        let (checks, _) = run_preflight_checks(
            &game,
            &Map::new(),
            &[ok_adapter],
            dir.path(),
            true,
            &mut ProbeCache::new(),
        );
        assert!(!checks.iter().any(|c| c["code"] == json!("BIOS_SHA1_DRIFT")));
    }

    #[test]
    fn preflight_batch_emits_by_platform_array_with_totals() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.nes");
        std::fs::write(&rom, b"NES").unwrap();
        let pid = write_preview(dir.path(), "preview-batch");
        // The top-level platform is a decoy: only candidate.platform counts.
        let mut decoy = candidate_item(&rom, "cand-nes", "NES", &pid);
        decoy["platform"] = json!("Arcade");
        let payload = json!({
            "items": [
                decoy,
                candidate_item(&rom, "cand-snes", "SNES", &pid),
                candidate_item(&rom, "cand-nes-2", "NES", &pid),
            ],
        });
        let state = json!({"games": [], "profiles": {}});
        let report =
            preflight_batch(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap();

        assert_eq!(report["results"].as_array().unwrap().len(), 3);
        let rows = report["by_platform"]
            .as_array()
            .expect("by_platform must be an array like Python's; Step 5 maps over it");
        assert_eq!(rows.len(), 2, "{rows:?}");
        assert_eq!(rows[0]["platform"], json!("NES"));
        assert_eq!(rows[1]["platform"], json!("SNES"));
        assert_eq!(rows[0]["total"], json!(2));
        assert_eq!(rows[1]["total"], json!(1));
        for row in rows {
            assert_rows_agree(row);
        }
    }

    #[test]
    fn preflight_batch_platform_rows_cover_every_result() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.nes");
        std::fs::write(&rom, b"NES").unwrap();
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Missing ROM", "platform": "SNES", "path": "/nonexistent/missing.sfc"},
            ],
            "profiles": {},
        });
        let pid = write_preview(dir.path(), "preview-covers");
        let payload = json!({
            "items": [
                {"game_id": "g1", "candidate": null},
                candidate_item(&rom, "cand-nes", "NES", &pid),
            ],
        });
        let report =
            preflight_batch(payload.as_object().unwrap(), &state, &[], dir.path()).unwrap();

        let results = report["results"].as_array().unwrap();
        assert_eq!(results.len(), 2);
        let rows = report["by_platform"].as_array().unwrap();
        let summed: u64 = rows.iter().map(|row| row["total"].as_u64().unwrap()).sum();
        assert_eq!(summed as usize, results.len());
        let totals = &report["totals"];
        assert_eq!(
            totals["ready"].as_u64().unwrap()
                + totals["warning"].as_u64().unwrap()
                + totals["blocked"].as_u64().unwrap(),
            results.len() as u64
        );
        for row in rows {
            assert_rows_agree(row);
        }
    }
}
