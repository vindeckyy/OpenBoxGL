//! Launch Doctor: validate launch readiness without spawning.
//! Mirrors `pkg/parity/parity_launch_doctor.py`.

use std::path::{Path, PathBuf};
use std::process::Command;

use openbox_core::ApiError;
use openbox_platform::{
    IS_LINUX, IS_MACOS, expand_user, flatpak_app_installed, resolve_native_executable, which,
};
use serde_json::{Map, Value, json};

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

fn flatpak_fs_allowed(app_id: &str, rom_path: &Path) -> bool {
    if !IS_LINUX || app_id.is_empty() {
        return true;
    }
    let Some(fp) = which("flatpak") else {
        return true;
    };
    let mut cmd = Command::new(fp);
    cmd.args(["info", "--show-permissions", app_id]);
    let Ok(out) =
        openbox_platform::run_command_timeout(cmd, std::time::Duration::from_secs(5), 256 * 1024)
    else {
        return false;
    };
    if !out.status.success() {
        return true;
    }
    flatpak_fs_granted(&String::from_utf8_lossy(&out.stdout), rom_path)
}

pub fn run_preflight_checks(
    game: &Value,
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_dir: &Path,
    deep: bool,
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

    if let Some(a) = adapter {
        let eff = apply_core_override(a, game);
        resolved["emulator_id"] = Value::String(eff.emulator_id.clone());
        resolved["adapter_id"] = Value::String(eff.adapter_id.clone());

        let native_exe = adapter_executable(&eff);
        let resolved_native = if native_exe.is_empty() {
            None
        } else {
            resolve_native_executable(&native_exe)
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
        } else if !fp_id.is_empty() && flatpak_app_installed(fp_id) {
            install_mode = "flatpak";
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
            && !flatpak_fs_allowed(fp_id, &rom_path)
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

        // Check RetroArch core presence when adapter specifies -L <core>
        let core_prefix: Vec<String> = if install_mode == "flatpak" {
            vec!["flatpak".to_owned()]
        } else {
            Vec::new()
        };
        let startup = resolved_startup_args(&eff);
        for idx in 0..startup.len().saturating_sub(1) {
            if startup[idx] == "-L" {
                let raw_core = &startup[idx + 1];
                let core = flatpak_core_path(raw_core, &core_prefix);
                if core.starts_with('/') && !Path::new(&core).is_file() {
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
        && let Ok(plan) = resolve_launch(game, profiles, adapters, data_dir, None)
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

pub fn preflight_single(
    payload: &Map<String, Value>,
    state: &Value,
    adapters: &[Adapter],
    data_dir: &Path,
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

    let (checks, resolved) = run_preflight_checks(&game, &profiles, adapters, data_dir, deep);
    let status = derive_status(&checks);
    Ok(json!({
        "status": status,
        "game_id": out_gid,
        "candidate_id": out_cid,
        "resolved": resolved,
        "checks": checks,
    }))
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
    let mut results = Vec::with_capacity(items.len());
    let mut ready = 0usize;
    let mut warning = 0usize;
    let mut blocked = 0usize;
    // Python returns a list of rows in first-seen order; the frontend maps over
    // it, so the order is kept here too.
    let mut by_platform: Vec<(String, [usize; 3])> = Vec::new();

    for item in items {
        let req_obj = if let Some(s) = item.as_str() {
            let mut m = Map::new();
            m.insert("game_id".into(), Value::String(s.to_owned()));
            m
        } else if let Some(obj) = item.as_object() {
            obj.clone()
        } else {
            continue;
        };
        if let Ok(res) = preflight_single(&req_obj, state, adapters, data_dir) {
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
            let plat = req_obj
                .get("candidate")
                .and_then(|candidate| candidate.get("platform"))
                .and_then(Value::as_str)
                .unwrap_or("Other")
                .to_owned();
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

    fn candidate_item(rom: &Path, candidate_id: &str, platform: &str) -> Value {
        json!({
            "game_id": null,
            "candidate": {
                "candidate_id": candidate_id,
                "path": rom.to_string_lossy(),
                "platform": platform,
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
    fn preflight_batch_emits_by_platform_array_with_totals() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("game.nes");
        std::fs::write(&rom, b"NES").unwrap();
        // The top-level platform is a decoy: only candidate.platform counts.
        let mut decoy = candidate_item(&rom, "cand-nes", "NES");
        decoy["platform"] = json!("Arcade");
        let payload = json!({
            "items": [
                decoy,
                candidate_item(&rom, "cand-snes", "SNES"),
                candidate_item(&rom, "cand-nes-2", "NES"),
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
        let payload = json!({
            "items": [
                {"game_id": "g1", "candidate": null},
                candidate_item(&rom, "cand-nes", "NES"),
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
