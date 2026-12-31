//! Wine prefix and Proton version discovery for Linux. Mirrors `pkg/parity/parity_wine.py`.

use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use openbox_platform::{IS_LINUX, expand_user, split_command, which};
use serde_json::{Value, json};

/// Lutris keeps its *runners* under `lutris/runners/wine`; a runner is not a
/// prefix, so that path belongs only in `DEFAULT_PROTON_ROOTS` below.
pub const DEFAULT_PREFIX_ROOTS: &[&str] = &[
    "~/.wine",
    "~/.local/share/wineprefixes",
    "~/.config/faugus-launcher/prefixes",
    "~/.local/share/bottles/bottles",
    "~/Games",
    "~/Faugus",
];

pub const DEFAULT_PROTON_ROOTS: &[&str] = &[
    "~/.steam/root/compatibilitytools.d",
    "~/.steam/steam/compatibilitytools.d",
    "~/.local/share/Steam/compatibilitytools.d",
    "~/.local/share/lutris/runners/wine",
    "~/.config/faugus-launcher/runners",
    "~/.local/share/faugus-launcher/runners",
];

pub fn list_wine_prefixes(search_roots: Option<&[&str]>) -> Vec<Value> {
    if !IS_LINUX {
        return Vec::new();
    }
    let roots = search_roots.unwrap_or(DEFAULT_PREFIX_ROOTS);
    let mut candidates: Vec<PathBuf> = Vec::new();
    for raw in roots {
        let base = expand_user(Path::new(raw));
        if !base.is_dir() {
            continue;
        }
        if base.join("drive_c").is_dir() {
            candidates.push(base.clone());
        }
        if let Ok(rd) = fs::read_dir(&base) {
            for ent in rd.flatten() {
                let child = ent.path();
                if child.is_symlink() || !child.is_dir() {
                    continue;
                }
                if child.join("drive_c").is_dir() {
                    candidates.push(child.clone());
                }
                if let Ok(grd) = fs::read_dir(&child) {
                    for gent in grd.flatten() {
                        let grand = gent.path();
                        // Depth 1 already refuses symlinks; depth 2 must too, or a
                        // symlinked grandchild pulls a prefix from outside the scan root
                        // into the list (RH-183).
                        if grand.is_symlink() || !grand.is_dir() {
                            continue;
                        }
                        if grand.join("drive_c").is_dir() {
                            candidates.push(grand);
                        }
                    }
                }
            }
        }
    }
    if let Ok(env_p) = std::env::var("WINEPREFIX")
        && !env_p.trim().is_empty()
    {
        let p = expand_user(Path::new(env_p.trim()));
        if p.is_dir() && p.join("drive_c").is_dir() {
            candidates.push(p);
        }
    }

    let mut seen = HashSet::new();
    let mut prefixes = Vec::new();
    for p in candidates {
        let key = fs::canonicalize(&p)
            .unwrap_or_else(|_| p.clone())
            .to_string_lossy()
            .into_owned();
        if !seen.insert(key) {
            continue;
        }
        let has_drive_c = p.join("drive_c").is_dir();
        let name = p
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        prefixes.push(json!({
            "path": p.to_string_lossy(),
            "has_drive_c": has_drive_c,
            "name": name,
        }));
    }
    prefixes.sort_by(|a, b| a["path"].as_str().cmp(&b["path"].as_str()));
    prefixes
}

pub fn list_proton_versions(search_roots: Option<&[&str]>) -> Vec<Value> {
    if !IS_LINUX {
        return Vec::new();
    }
    let mut versions = Vec::new();
    let mut seen = HashSet::new();

    for exe in ["wine", "wine64", "proton", "umu-run", "umu-launcher"] {
        if let Some(found) = which(exe) {
            let s = found.to_string_lossy().into_owned();
            if seen.insert(s.clone()) {
                versions.push(json!({"name": s, "path": s, "source": "path"}));
            }
        }
    }
    if which("flatpak").is_some() {
        let mut cmd = Command::new("flatpak");
        cmd.args(["list", "--app", "--columns=application"]);
        if let Ok(out) = openbox_platform::run_command_timeout(
            cmd,
            std::time::Duration::from_secs(10),
            512 * 1024,
        ) && out.status.success()
        {
            let text = String::from_utf8_lossy(&out.stdout);
            for line in text.lines() {
                let app = line.trim();
                let lower = app.to_ascii_lowercase();
                // `flatpak list` reports the same app for `--user` and `--system`
                // installs; native runners are deduplicated through `seen`, so Flatpak
                // entries must be too (RH-183).
                if (lower.contains("wine") || lower.contains("proton") || lower.contains("faugus"))
                    && seen.insert(format!("flatpak:{app}"))
                {
                    versions.push(
                        json!({"name": app, "path": format!("flatpak:{app}"), "source": "flatpak"}),
                    );
                }
            }
        }
    }
    let roots = search_roots.unwrap_or(DEFAULT_PROTON_ROOTS);
    for raw in roots {
        let base = expand_user(Path::new(raw));
        if !base.is_dir() {
            continue;
        }
        let Ok(rd) = fs::read_dir(&base) else {
            continue;
        };
        for ent in rd.flatten() {
            let child = ent.path();
            if child.is_symlink() || !child.is_dir() {
                continue;
            }
            let name = child
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default();
            // A runner directory has to actually hold a runner: a version name
            // alone (or a stray folder named "wine-notes") is not one.
            let has_proton = child.join("proton").is_file()
                || child.join("files/bin/wine").is_file()
                || child.join("dist/bin/wine").is_file()
                || child.join("bin/wine").is_file();
            if has_proton {
                let key = fs::canonicalize(&child)
                    .unwrap_or_else(|_| child.clone())
                    .to_string_lossy()
                    .into_owned();
                if seen.insert(key) {
                    versions.push(json!({
                        "name": name,
                        "path": child.to_string_lossy(),
                        "source": base.to_string_lossy(),
                    }));
                }
            }
        }
    }
    versions.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
    versions
}

pub fn get_prefix_for_game(game: &Value) -> String {
    if !IS_LINUX {
        return String::new();
    }
    for key in ["wine_prefix", "prefix", "WINEPREFIX"] {
        if let Some(val) = game.get(key).and_then(Value::as_str)
            && !val.is_empty()
        {
            let p = expand_user(Path::new(val));
            if p.is_dir() {
                return p.to_string_lossy().into_owned();
            }
        }
    }
    let launch = game.get("launch").and_then(Value::as_str).unwrap_or("");
    if launch.contains("WINEPREFIX=")
        && let Ok(parts) = split_command(launch)
    {
        for part in parts {
            if let Some(rest) = part.strip_prefix("WINEPREFIX=") {
                let p = expand_user(Path::new(rest.trim()));
                let s = p.to_string_lossy().into_owned();
                if !s.is_empty() {
                    return s;
                }
            }
        }
    }
    String::new()
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;

    /// RH-183: depth 1 refuses symlinked children; depth 2 let a symlinked grandchild
    /// pull a prefix from outside the scan root into the list.
    #[test]
    fn list_wine_prefixes_ignores_symlinked_grandchildren() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().expect("temp dir");
        let root = dir.path().join("bottles");
        let outside = dir.path().join("outside/bottle");
        fs::create_dir_all(outside.join("drive_c")).expect("outside prefix");
        // A real, two-level-deep prefix: bottles/<group>/<bottle>/drive_c.
        let real = root.join("group/real-bottle");
        fs::create_dir_all(real.join("drive_c")).expect("real prefix");
        // The same shape, but the bottle itself is a symlink out of the tree.
        symlink(&outside, root.join("group/escaped-bottle")).expect("symlink");

        let root_str = root.to_string_lossy().into_owned();
        let found = list_wine_prefixes(Some(&[root_str.as_str()]));
        let paths: Vec<String> = found
            .iter()
            .filter_map(|p| p["path"].as_str().map(str::to_owned))
            .collect();
        assert!(
            paths.iter().any(|p| p.ends_with("real-bottle")),
            "{paths:?}"
        );
        assert!(
            !paths.iter().any(|p| p.contains("escaped-bottle")),
            "a symlinked grandchild must not be listed: {paths:?}"
        );
    }
}
