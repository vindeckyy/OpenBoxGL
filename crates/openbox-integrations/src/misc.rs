//! External integrations: OBS recording directory/status/attach and MAME high scores
//! export/import (`pkg/parity/parity_integrations.py`).

use std::collections::HashSet;
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use jiff::Timestamp;
use openbox_io::{atomic_copy_stream, atomic_write_text};
use openbox_platform::{
    contained_path, expand_user, home_dir, safe_filename_component, user_symlink_component,
};
use serde_json::{Map, Value, json};

pub fn mame_highscore_path(home: Option<&Path>) -> PathBuf {
    let base = home
        .map(Path::to_path_buf)
        .unwrap_or_else(|| home_dir().unwrap_or_else(|| PathBuf::from(".")));
    let candidates = [
        base.join(".mame/hi"),
        base.join(".config/mame/hi"),
        base.join(".var/app/org.mamedev.MAME/config/mame/hi"),
    ];
    for p in &candidates {
        if p.exists() {
            return p.clone();
        }
    }
    candidates[0].clone()
}

pub fn read_local_highscores(game: &Value, home: Option<&Path>) -> Vec<Value> {
    let rom = game
        .get("rom_name")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.trim().to_owned())
        .unwrap_or_else(|| {
            Path::new(game.get("path").and_then(Value::as_str).unwrap_or(""))
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .trim()
                .to_owned()
        });
    if rom.is_empty() || rom.chars().any(|c| matches!(c, '*' | '?' | '[' | ']')) {
        return Vec::new();
    }
    let root = mame_highscore_path(home);
    let Ok(root_resolved) = fs::canonicalize(&root) else {
        return Vec::new();
    };
    let Ok(rd) = fs::read_dir(&root) else {
        return Vec::new();
    };
    let mut scores = Vec::new();
    for entry in rd.flatten() {
        let p = entry.path();
        let name = entry.file_name().to_string_lossy().into_owned();
        if !name.starts_with(&rom) {
            continue;
        }
        let Ok(meta) = fs::symlink_metadata(&p) else {
            continue;
        };
        if meta.file_type().is_symlink() || !meta.is_file() {
            continue;
        }
        let Ok(resolved) = fs::canonicalize(&p) else {
            continue;
        };
        if !resolved.starts_with(&root_resolved) {
            continue;
        }
        let label = p
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or(&name)
            .to_owned();
        scores.push(json!({
            "file": name,
            "size": meta.len(),
            "label": label,
        }));
    }
    scores
}

pub fn export_highscores(
    game: &Value,
    export_dir: &Path,
    home: Option<&Path>,
) -> Result<Value, String> {
    let root = mame_highscore_path(home);
    fs::create_dir_all(export_dir).map_err(|e| e.to_string())?;
    let mut copied = Vec::new();
    for score in read_local_highscores(game, home) {
        let Some(fname) = score.get("file").and_then(Value::as_str) else {
            continue;
        };
        let src = root.join(fname);
        if !src.is_file() {
            continue;
        }
        let dst = export_dir.join(fname);
        fs::copy(&src, &dst).map_err(|e| e.to_string())?;
        // Record the bundle-relative name: an absolute path in the manifest made the
        // bundle un-restorable as soon as it was moved to another folder or machine.
        copied.push(fname.to_owned());
    }
    let rom = game
        .get("rom_name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| {
            Path::new(game.get("path").and_then(Value::as_str).unwrap_or(""))
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_owned()
        });
    let manifest_path = export_dir.join("highscores.json");
    let manifest = json!({
        "format": 1,
        "exported_at": Timestamp::now().strftime("%Y-%m-%dT%H:%M:%S").to_string(),
        "game": game.get("name").cloned().unwrap_or(Value::Null),
        "rom": rom,
        "files": copied,
    });
    let text = serde_json::to_string_pretty(&manifest).map_err(|e| e.to_string())? + "\n";
    atomic_write_text(&manifest_path, &text, 0o600).map_err(|e| e.to_string())?;
    Ok(json!({
        "files": copied,
        "manifest": manifest_path.to_string_lossy(),
    }))
}

pub fn import_highscores(
    game: &Value,
    import_dir: &Path,
    home: Option<&Path>,
) -> Result<Vec<String>, String> {
    // `Path::new("")` is `.`, so an omitted `path` used to resolve to the
    // server's own working directory and copy every regular file it found into
    // the MAME high-score folder.
    if import_dir.as_os_str().is_empty() || import_dir.to_string_lossy().trim().is_empty() {
        return Err("An import folder is required.".to_owned());
    }
    if !import_dir.is_absolute() {
        return Err("The import folder must be an absolute path.".to_owned());
    }
    if user_symlink_component(import_dir).is_some() {
        return Err("The import folder may not contain symlinks.".to_owned());
    }
    let folder = expand_user(import_dir);
    if !folder.is_dir() {
        return Err("The import folder does not exist.".to_owned());
    }
    let manifest = folder.join("highscores.json");
    let files: Vec<String> = if manifest.is_file() {
        let raw = fs::read_to_string(&manifest)
            .map_err(|_| "High score bundle is invalid.".to_owned())?;
        let parsed: Value =
            serde_json::from_str(&raw).map_err(|_| "High score bundle is invalid.".to_owned())?;
        parsed
            .get("files")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default()
    } else {
        // A bundle without a manifest is a folder of `.hi` files, nothing
        // more: every regular file used to be copied into the high-score dir.
        fs::read_dir(&folder)
            .ok()
            .into_iter()
            .flatten()
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_file())
            .filter(|p| {
                p.extension()
                    .and_then(|ext| ext.to_str())
                    .is_some_and(|ext| ext.eq_ignore_ascii_case("hi"))
            })
            .map(|p| p.to_string_lossy().into_owned())
            .collect()
    };

    let raw_rom = game
        .get("rom_name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| {
            Path::new(game.get("path").and_then(Value::as_str).unwrap_or(""))
                .file_stem()
                .and_then(|s| s.to_str())
                .filter(|s| !s.is_empty())
                .unwrap_or("game")
                .to_owned()
        });
    let rom = safe_filename_component(&raw_rom, "rom_name").map_err(|e| e.to_string())?;
    let target = mame_highscore_path(home);
    fs::create_dir_all(&target).map_err(|e| e.to_string())?;
    let folder_resolved = fs::canonicalize(&folder).map_err(|e| e.to_string())?;

    let mut restored = Vec::new();
    for file_str in files {
        let cand = Path::new(&file_str);
        // Manifests written by older builds hold absolute paths. Prefer the entry when it
        // still resolves inside the bundle, then fall back to its file name inside the
        // bundle, so a moved/restored bundle keeps importing.
        let inside_bundle = |p: &Path| -> Option<PathBuf> {
            let source = fs::canonicalize(p).ok()?;
            if source.starts_with(&folder_resolved) && source.is_file() {
                Some(source)
            } else {
                None
            }
        };
        let primary = if cand.is_absolute() {
            cand.to_path_buf()
        } else {
            folder.join(cand)
        };
        let source = inside_bundle(&primary).or_else(|| {
            let name = cand.file_name()?;
            inside_bundle(&folder.join(name))
        });
        let Some(source) = source else {
            continue;
        };
        let sname = source
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("score.hi");
        let dest_name = if sname.contains(&rom) {
            sname.to_owned()
        } else {
            format!("{rom}-{sname}")
        };
        let dest = contained_path(&target, &[dest_name.as_str()]).map_err(|e| e.to_string())?;
        let mut f = File::open(&source).map_err(|e| e.to_string())?;
        atomic_copy_stream(&mut f, &dest, 0o600, Some(64 * 1024 * 1024))
            .map_err(|e| e.to_string())?;
        restored.push(dest.to_string_lossy().into_owned());
    }
    if restored.is_empty() {
        return Err("No high score files were found in the import bundle.".to_owned());
    }
    Ok(restored)
}

pub fn obs_recording_directory(home: Option<&Path>) -> PathBuf {
    let base = home
        .map(Path::to_path_buf)
        .unwrap_or_else(|| home_dir().unwrap_or_else(|| PathBuf::from(".")));
    let profile_roots = [
        base.join(".config/obs-studio/basic/profiles"),
        base.join(".var/app/com.obsproject.Studio/config/obs-studio/basic/profiles"),
    ];
    for profiles in profile_roots {
        let Ok(rd) = fs::read_dir(&profiles) else {
            continue;
        };
        let mut dirs: Vec<PathBuf> = rd
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect();
        dirs.sort();
        dirs.reverse();
        for profile in dirs {
            let ini = profile.join("basic.ini");
            let Ok(text) = fs::read_to_string(&ini) else {
                continue;
            };
            // `[Output] Mode=Advanced` decides which section holds the recording
            // path: `AdvOut/RecFilePath` for Advanced, `SimpleOutput/FilePath`
            // otherwise. Taking whichever section came first returned the stale
            // Simple path for an Advanced profile. Collected first because the
            // `[Output]` section can appear after the one holding the path.
            let mut section = String::new();
            let mut mode = String::new();
            let mut simple = String::new();
            let mut advanced = String::new();
            for line in text.trim_start_matches('\u{feff}').lines() {
                let trimmed = line.trim();
                if trimmed.starts_with('[') && trimmed.ends_with(']') {
                    section = trimmed[1..trimmed.len() - 1].trim().to_owned();
                    continue;
                }
                let Some((k, v)) = trimmed.split_once('=') else {
                    continue;
                };
                let key = k.trim();
                let val = v.trim();
                if val.is_empty() {
                    continue;
                }
                match (section.as_str(), key) {
                    ("Output", "Mode") => mode = val.to_lowercase(),
                    ("SimpleOutput", "FilePath") if simple.is_empty() => {
                        simple = val.to_owned();
                    }
                    ("AdvOut", "RecFilePath") if advanced.is_empty() => {
                        advanced = val.to_owned();
                    }
                    _ => {}
                }
            }
            let chosen = if mode == "advanced" {
                if advanced.is_empty() {
                    simple
                } else {
                    advanced
                }
            } else if simple.is_empty() {
                advanced
            } else {
                simple
            };
            if !chosen.is_empty() {
                return expand_user(Path::new(&chosen));
            }
        }
    }
    base.join("Videos")
}

fn find_latest_recording_in(dir: &Path, since_secs: Option<f64>) -> Option<String> {
    const EXTS: &[&str] = &["mp4", "mkv", "mov", "flv", "webm"];
    /// `GET /api/v2/obs/status` scans `~/Videos` on every call, so a directory symlink
    /// loop there used to recurse until the stack overflowed. Cap the depth and never
    /// re-enter a directory: both are needed, since a loop is not always a deep tree.
    const MAX_WALK_DEPTH: usize = 64;
    fn walk(
        dir: &Path,
        depth: usize,
        visited: &mut HashSet<PathBuf>,
        since_secs: Option<f64>,
        best: &mut Option<(f64, PathBuf)>,
    ) {
        if depth >= MAX_WALK_DEPTH {
            return;
        }
        let Ok(rd) = fs::read_dir(dir) else {
            return;
        };
        for entry in rd.flatten() {
            let p = entry.path();
            if p.is_dir() {
                let real = fs::canonicalize(&p).unwrap_or_else(|_| p.clone());
                if visited.insert(real) {
                    walk(&p, depth + 1, visited, since_secs, best);
                }
            } else if p.is_file() {
                let ext = p
                    .extension()
                    .and_then(|e| e.to_str())
                    .map(str::to_lowercase)
                    .unwrap_or_default();
                if !EXTS.contains(&ext.as_str()) {
                    continue;
                }
                let Ok(mtime) = fs::metadata(&p)
                    .and_then(|m| m.modified())
                    .and_then(|t| t.duration_since(UNIX_EPOCH).map_err(std::io::Error::other))
                else {
                    continue;
                };
                let secs = mtime.as_secs_f64();
                if let Some(cutoff) = since_secs
                    && secs < cutoff - 1.0
                {
                    continue;
                }
                if best.as_ref().is_none_or(|(b, _)| secs > *b) {
                    *best = Some((secs, p));
                }
            }
        }
    }
    let root = expand_user(dir);
    if !root.is_dir() {
        return None;
    }
    let mut best = None;
    let mut visited: HashSet<PathBuf> = HashSet::new();
    if let Ok(real) = fs::canonicalize(&root) {
        visited.insert(real);
    }
    walk(&root, 0, &mut visited, since_secs, &mut best);
    best.map(|(_, p)| p.to_string_lossy().into_owned())
}

fn pgrep_running(name: &str) -> bool {
    let mut cmd = Command::new("pgrep");
    cmd.args(["-x", name]);
    openbox_platform::run_command_timeout(cmd, Duration::from_secs(5), 16 * 1024)
        .is_ok_and(|o| o.status.success())
}

pub fn obs_recording_status(home: Option<&Path>) -> Value {
    let dir = obs_recording_directory(home);
    let latest = find_latest_recording_in(&dir, None);
    // The `obs` executable is not on PATH for a Flatpak install (which
    // `obs_recording_directory` explicitly supports), so gating on it reported
    // `running: false` forever. The process is called `obs` either way.
    let running = pgrep_running("obs");
    let cutoff = SystemTime::now()
        .checked_sub(Duration::from_secs(120))
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64());
    let recording = running && find_latest_recording_in(&dir, cutoff).is_some();
    json!({
        "running": running,
        "recording": recording,
        "directory": dir.to_string_lossy(),
        "latest_recording": latest,
    })
}

/// Video containers `attach_recording` accepts.
const RECORDING_EXTENSIONS: &[&str] = &["mp4", "mkv", "mov", "flv", "webm"];

pub fn attach_recording(game: &mut Map<String, Value>, video_path: &str) -> Result<String, String> {
    let text = video_path.trim();
    if text.is_empty() || text.contains('\0') {
        return Err("Recording path is empty or invalid.".to_owned());
    }
    let path = expand_user(Path::new(text));
    if !path.is_absolute() {
        return Err("Recording path must be absolute.".to_owned());
    }
    // `/api/v2/obs/attach` is reachable over HTTP, so this is the only gate between a
    // caller and `library.json`: without these checks any existing file (`/etc/passwd`,
    // an SSH key, a symlink to either) could be attached and recorded as the game's
    // video, and the error message alone was a local file-existence oracle.
    if user_symlink_component(&path).is_some() {
        return Err("Recording path may not contain a symlink.".to_owned());
    }
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
        .unwrap_or_default();
    if !RECORDING_EXTENSIONS.contains(&ext.as_str()) {
        return Err("Recording must be a video file (.mp4, .mkv, .mov, .flv or .webm).".to_owned());
    }
    if !path.is_file() {
        return Err("Recording file not found.".to_owned());
    }
    let s = path.to_string_lossy().into_owned();
    game.insert("video_recording".into(), Value::String(s.clone()));
    if game
        .get("video")
        .and_then(Value::as_str)
        .is_none_or(str::is_empty)
    {
        game.insert("video".into(), Value::String(s.clone()));
    }
    Ok(s)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// File names of the installed high-score files, whatever their directory.
    fn installed_names(paths: &[String]) -> Vec<String> {
        paths
            .iter()
            .filter_map(|p| {
                Path::new(p)
                    .file_name()
                    .and_then(|n| n.to_str())
                    .map(str::to_owned)
            })
            .collect()
    }

    #[test]
    fn a_recording_must_be_a_video_file_inside_the_users_own_tree() {
        // RH-149: any existing file (`/etc/passwd`, a symlink to it) could be attached.
        let mut game = Map::new();
        assert!(attach_recording(&mut game, "/etc/passwd").is_err());
        assert!(attach_recording(&mut game, "").is_err());
        assert!(attach_recording(&mut game, "relative.mp4").is_err());
        assert!(attach_recording(&mut game, "/nonexistent/clip.mp4").is_err());
        assert!(game.get("video_recording").is_none());

        let dir = tempfile::tempdir().expect("temp dir");
        let clip = dir.path().join("clip.mp4");
        fs::write(&clip, b"MP4").expect("write");
        let attached = attach_recording(&mut game, &clip.to_string_lossy()).expect("attach");
        assert_eq!(game["video_recording"], json!(attached));
        assert_eq!(game["video"], json!(attached));
    }

    #[cfg(unix)]
    #[test]
    fn a_symlinked_recording_is_refused() {
        use std::os::unix::fs::symlink;

        let dir = tempfile::tempdir().expect("temp dir");
        let real = dir.path().join("real.mp4");
        fs::write(&real, b"MP4").expect("write");
        let link = dir.path().join("link.mp4");
        symlink(&real, &link).expect("symlink");

        let mut game = Map::new();
        let err = attach_recording(&mut game, &link.to_string_lossy()).expect_err("must refuse");
        assert!(err.contains("symlink"), "{err}");
        assert!(game.get("video_recording").is_none());
    }

    #[test]
    fn an_exported_highscore_manifest_is_relocatable() {
        // RH-148: absolute paths in the manifest made a moved bundle un-restorable.
        let home = tempfile::tempdir().expect("home");
        let root = mame_highscore_path(Some(home.path()));
        fs::create_dir_all(&root).expect("hi dir");
        fs::write(root.join("pacman.hi"), b"HI").expect("hi");

        let bundle_a = home.path().join("bundle-a");
        let game = json!({"name": "Pac-Man", "rom_name": "pacman"});
        let manifest = export_highscores(&game, &bundle_a, Some(home.path())).expect("export");
        assert_eq!(manifest["files"], json!(["pacman.hi"]));

        // Move the bundle somewhere else and restore from the new location.
        let bundle_b = home.path().join("moved").join("bundle-b");
        fs::create_dir_all(bundle_b.parent().unwrap()).expect("parent");
        fs::rename(&bundle_a, &bundle_b).expect("move");
        let restored = import_highscores(&game, &bundle_b, Some(home.path())).expect("import");
        assert_eq!(installed_names(&restored), vec!["pacman.hi".to_owned()]);
    }

    #[test]
    fn an_absolute_manifest_entry_falls_back_to_the_bundle() {
        // A manifest written by an older build holds the exporter's absolute path; the
        // importer must resolve the file inside the bundle instead of skipping it.
        let home = tempfile::tempdir().expect("home");
        let root = mame_highscore_path(Some(home.path()));
        fs::create_dir_all(&root).expect("hi dir");
        let bundle = home.path().join("bundle");
        fs::create_dir_all(&bundle).expect("bundle");
        fs::write(bundle.join("pacman.hi"), b"HI").expect("hi");
        fs::write(
            bundle.join("highscores.json"),
            serde_json::to_string(&json!({
                "format": 1,
                "rom": "pacman",
                "files": ["/home/someone-else/bundle/pacman.hi"],
            }))
            .unwrap(),
        )
        .expect("manifest");

        let game = json!({"name": "Pac-Man", "rom_name": "pacman"});
        let restored = import_highscores(&game, &bundle, Some(home.path())).expect("import");
        assert_eq!(installed_names(&restored), vec!["pacman.hi".to_owned()]);
    }

    #[cfg(unix)]
    #[test]
    fn a_recording_directory_symlink_loop_terminates() {
        // RH-142: `GET /api/v2/obs/status` walks `~/Videos` on every call; a loop there
        // recursed until the stack overflowed.
        use std::os::unix::fs::symlink;

        let dir = tempfile::tempdir().expect("temp dir");
        let videos = dir.path().join("Videos");
        fs::create_dir_all(videos.join("inner")).expect("dirs");
        let clip = videos.join("inner").join("clip.mp4");
        fs::write(&clip, b"MP4").expect("clip");
        symlink(&videos, videos.join("inner").join("loop")).expect("loop symlink");

        let found = find_latest_recording_in(&videos, None).expect("found a recording");
        assert_eq!(found, clip.to_string_lossy());
    }

    #[test]
    fn obs_advanced_mode_reads_the_advanced_recording_path() {
        // PP-168: the reader took whichever section came first, so an Advanced
        // profile returned the stale `[SimpleOutput]` path.
        let dir = tempfile::tempdir().expect("temp dir");
        let profile = dir
            .path()
            .join(".config/obs-studio/basic/profiles/Untitled");
        fs::create_dir_all(&profile).expect("profile");
        fs::write(
            profile.join("basic.ini"),
            "[SimpleOutput]\nFilePath=/old\n[Output]\nMode=Advanced\n[AdvOut]\nRecFilePath=/new-clips\n",
        )
        .expect("ini");
        assert_eq!(
            obs_recording_directory(Some(dir.path())),
            PathBuf::from("/new-clips")
        );
    }

    #[test]
    fn a_percent_token_in_basic_ini_is_not_a_configparser_error() {
        // PP-168: OBS writes `%` strftime tokens into FilePath.
        let dir = tempfile::tempdir().expect("temp dir");
        let profile = dir
            .path()
            .join(".config/obs-studio/basic/profiles/Untitled");
        fs::create_dir_all(&profile).expect("profile");
        fs::write(
            profile.join("basic.ini"),
            "[SimpleOutput]\nFilePath=/tmp/%CCYY-recordings\n",
        )
        .expect("ini");
        assert_eq!(
            obs_recording_directory(Some(dir.path())),
            PathBuf::from("/tmp/%CCYY-recordings")
        );
    }
}
