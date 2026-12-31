//! Legacy platform importers for PICO-8, MSU-1, and Amiga WHDLoad
//! (`pkg/parity/parity_legacy_import.py`).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

use openbox_core::ApiError;
use openbox_platform::expand_user;
use serde_json::{Value, json};

const WHDLOAD_SYSTEM_DRAWERS: &[&str] = &["c", "libs", "devs"];

/// Depth cap for the legacy importers' directory walks.
///
/// A directory symlink loop (`ln -s .. loop`) used to recurse forever: the walkers
/// followed symlinks with no visited set, so a PICO-8 or WHDLoad folder could hang the
/// request (or overflow the stack in `misc::find_latest_recording_in`).
const MAX_WALK_DEPTH: usize = 64;

fn required_root(folder: &str) -> Result<PathBuf, ApiError> {
    let root = expand_user(Path::new(folder));
    if !root.is_dir() {
        return Err(ApiError::not_found(format!(
            "Folder does not exist: {}",
            root.display()
        )));
    }
    Ok(root)
}

fn imported_at() -> String {
    jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string()
}

fn walk_files(root: &Path, errors: &mut Vec<String>) -> Vec<PathBuf> {
    let mut seen: BTreeMap<String, PathBuf> = BTreeMap::new();
    let mut visited_dirs: HashSet<PathBuf> = HashSet::new();
    if let Ok(real) = fs::canonicalize(root) {
        visited_dirs.insert(real);
    }
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        if depth >= MAX_WALK_DEPTH {
            errors.push(format!("{}: directory nesting too deep", dir.display()));
            continue;
        }
        let rd = match fs::read_dir(&dir) {
            Ok(r) => r,
            Err(err) => {
                errors.push(format!("{}: {err}", dir.display()));
                continue;
            }
        };
        let mut entries: Vec<PathBuf> = rd.filter_map(Result::ok).map(|e| e.path()).collect();
        entries.sort_by_key(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("")
                .to_lowercase()
        });
        let mut subdirs = Vec::new();
        for path in entries {
            let meta = match fs::metadata(&path) {
                Ok(m) => m,
                Err(err) => {
                    errors.push(format!("{}: {err}", path.display()));
                    continue;
                }
            };
            if meta.is_dir() {
                // Follow the symlink once, but never re-enter a directory we already
                // walked: that is exactly what a loop looks like.
                let real = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
                if visited_dirs.insert(real) {
                    subdirs.push(path);
                }
            } else if meta.is_file() {
                let real = fs::canonicalize(&path)
                    .unwrap_or_else(|_| path.clone())
                    .to_string_lossy()
                    .into_owned();
                let key = real.to_lowercase();
                let is_link = fs::symlink_metadata(&path)
                    .map(|m| m.file_type().is_symlink())
                    .unwrap_or(false);
                let replace = match seen.get(&key) {
                    None => true,
                    Some(existing) => {
                        let ex_link = fs::symlink_metadata(existing)
                            .map(|m| m.file_type().is_symlink())
                            .unwrap_or(false);
                        ex_link && !is_link
                    }
                };
                if replace {
                    seen.insert(key, path);
                }
            }
        }
        subdirs.reverse();
        stack.extend(subdirs.into_iter().map(|p| (p, depth + 1)));
    }
    seen.into_values().collect()
}

fn walk_msu_dirs(root: &Path, errors: &mut Vec<String>) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let mut visited_dirs: HashSet<PathBuf> = HashSet::new();
    if let Ok(real) = fs::canonicalize(root) {
        visited_dirs.insert(real);
    }
    let mut stack = vec![(root.to_path_buf(), 0usize)];
    while let Some((dir, depth)) = stack.pop() {
        if depth >= MAX_WALK_DEPTH {
            errors.push(format!("{}: directory nesting too deep", dir.display()));
            continue;
        }
        let rd = match fs::read_dir(&dir) {
            Ok(r) => r,
            Err(err) => {
                errors.push(format!("{}: {err}", dir.display()));
                continue;
            }
        };
        let mut subdirs: Vec<PathBuf> = rd
            .filter_map(Result::ok)
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            // A symlink loop would otherwise queue the same directory forever.
            .filter(|p| {
                let real = fs::canonicalize(p).unwrap_or_else(|_| p.clone());
                visited_dirs.insert(real)
            })
            .collect();
        subdirs.sort_by_key(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("")
                .to_lowercase()
        });
        for sub in &subdirs {
            if sub
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| n.to_lowercase().ends_with(".msu"))
            {
                found.push(sub.clone());
            }
        }
        subdirs.reverse();
        stack.extend(subdirs.into_iter().map(|p| (p, depth + 1)));
    }
    found
}

pub fn import_pico8(folder: &str, errors: &mut Vec<String>) -> Result<Vec<Value>, ApiError> {
    let root = required_root(folder)?;
    let now = imported_at();
    let mut games = Vec::new();
    let mut seen = HashSet::new();
    for path in walk_files(&root, errors) {
        let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let lower = name.to_lowercase();
        let title = if lower.ends_with(".p8.png") {
            &name[..name.len() - ".p8.png".len()]
        } else if lower.ends_with(".p8") {
            &name[..name.len() - ".p8".len()]
        } else {
            continue;
        };
        let real = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
        if !seen.insert(real) {
            continue;
        }
        games.push(json!({
            "name": title,
            "platform": "PICO-8",
            "genre": "",
            "path": path.to_string_lossy(),
            "source": "PICO-8",
            "emulator_adapter_id": "pico8-pico8",
            "added_at": now,
        }));
    }
    Ok(games)
}

fn sibling_roms(parent: &Path, errors: &mut Vec<String>) -> HashMap<String, PathBuf> {
    let mut roms = HashMap::new();
    let rd = match fs::read_dir(parent) {
        Ok(r) => r,
        Err(err) => {
            errors.push(format!("{}: {err}", parent.display()));
            return roms;
        }
    };
    let mut entries: Vec<PathBuf> = rd.filter_map(Result::ok).map(|e| e.path()).collect();
    entries.sort_by_key(|p| {
        p.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_lowercase()
    });
    for entry in entries {
        if !entry.is_file() {
            continue;
        }
        let ext = entry
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{}", e.to_lowercase()))
            .unwrap_or_default();
        if !matches!(ext.as_str(), ".sfc" | ".smc") {
            continue;
        }
        if let Some(stem) = entry.file_stem().and_then(|s| s.to_str()) {
            roms.entry(stem.to_lowercase()).or_insert(entry);
        }
    }
    roms
}

pub fn import_msu1(folder: &str, errors: &mut Vec<String>) -> Result<Vec<Value>, ApiError> {
    let root = required_root(folder)?;
    let now = imported_at();
    let mut games = Vec::new();
    let mut seen = HashSet::new();
    for msu_dir in walk_msu_dirs(&root, errors) {
        let name = msu_dir.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let stem = &name[..name.len().saturating_sub(".msu".len())];
        let Some(parent) = msu_dir.parent() else {
            continue;
        };
        let roms = sibling_roms(parent, errors);
        let Some(rom) = roms.get(&stem.to_lowercase()) else {
            errors.push(format!(
                "{}: no matching .sfc or .smc ROM found",
                msu_dir.display()
            ));
            continue;
        };
        let real = fs::canonicalize(rom).unwrap_or_else(|_| rom.clone());
        if !seen.insert(real) {
            continue;
        }
        games.push(json!({
            "name": rom.file_stem().and_then(|s| s.to_str()).unwrap_or(""),
            "platform": "SNES",
            "genre": "",
            "path": rom.to_string_lossy(),
            "source": "MSU-1",
            "msu1": true,
            "msu_path": msu_dir.to_string_lossy(),
            "added_at": now,
        }));
    }
    Ok(games)
}

fn in_whdload_system_drawer(root: &Path, path: &Path) -> bool {
    let Ok(rel) = path.strip_prefix(root) else {
        return false;
    };
    let mut comps: Vec<&str> = rel
        .components()
        .filter_map(|c| c.as_os_str().to_str())
        .collect();
    if comps.len() <= 1 {
        return false;
    }
    comps.pop();
    comps
        .iter()
        .any(|p| WHDLOAD_SYSTEM_DRAWERS.contains(&p.to_lowercase().as_str()))
}

pub fn import_whdload(folder: &str, errors: &mut Vec<String>) -> Result<Vec<Value>, ApiError> {
    let root = required_root(folder)?;
    let now = imported_at();
    let mut games = Vec::new();
    let mut seen = HashSet::new();
    for path in walk_files(&root, errors) {
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{}", e.to_lowercase()))
            .unwrap_or_default();
        if !matches!(ext.as_str(), ".lha" | ".slave" | ".hdf") {
            continue;
        }
        if in_whdload_system_drawer(&root, &path) {
            continue;
        }
        let real = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
        if !seen.insert(real) {
            continue;
        }
        games.push(json!({
            "name": path.file_stem().and_then(|s| s.to_str()).unwrap_or(""),
            "platform": "Amiga",
            "genre": "",
            "path": path.to_string_lossy(),
            "source": "WHDLoad",
            "emulator_adapter_id": "amiga-whdload",
            "added_at": now,
        }));
    }
    Ok(games)
}

#[cfg(test)]
mod walk_tests {
    use super::*;

    #[cfg(unix)]
    #[test]
    fn a_directory_symlink_loop_does_not_walk_forever() {
        // RH-142: `fs::metadata(..).is_dir()` follows symlinks and nothing tracked visited
        // directories, so `ln -s .. loop` made the import run forever.
        use std::os::unix::fs::symlink;

        let dir = tempfile::tempdir().expect("temp dir");
        let root = dir.path().join("pico8");
        fs::create_dir_all(root.join("games")).expect("dirs");
        fs::write(root.join("games").join("celeste.p8"), b"P8").expect("cart");
        symlink(&root, root.join("games").join("loop")).expect("loop");

        let mut errors = Vec::new();
        let files = walk_files(&root, &mut errors);
        assert_eq!(files.len(), 1, "only the real cart is found: {files:?}");

        let mut errors = Vec::new();
        let msu = walk_msu_dirs(&root, &mut errors);
        assert!(msu.is_empty(), "{msu:?}");
    }
}
