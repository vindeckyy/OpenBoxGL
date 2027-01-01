//! Missing-file repair wizard (`pkg/parity/parity_repair.py`).

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};

use openbox_platform::user_symlink_component;

use crate::saves::{expand_user_path, resolve_non_strict};

pub const MAX_SCAN_ITEMS: usize = 2000;
pub const MAX_CANDIDATES: usize = 20_000;
pub const MAX_FOLDER_DEPTH: usize = 8;
pub const MAX_PATH_LENGTH: usize = 4096;
pub const MAX_AMBIGUOUS_CHOICES: usize = 5;

pub const KIND_GAME: &str = "game";
pub const KIND_MEDIA: &str = "media";

pub const MEDIA_FIELDS: &[&str] = &[
    "cover",
    "background",
    "fanart",
    "banner",
    "clear_logo",
    "icon",
    "box_back",
    "box_spine",
    "box_3d",
    "title_screen",
    "cart_front",
    "cart_back",
    "disc",
    "advertisement",
    "manual",
    "video",
    "music",
    "video_snap",
    "video_theme",
    "video_trailer",
];

pub const REPAIR_FIELDS: &[&str] = &[
    "path",
    "cover",
    "background",
    "fanart",
    "banner",
    "clear_logo",
    "icon",
    "box_back",
    "box_spine",
    "box_3d",
    "title_screen",
    "cart_front",
    "cart_back",
    "disc",
    "advertisement",
    "manual",
    "video",
    "music",
    "video_snap",
    "video_theme",
    "video_trailer",
];

pub fn resolve_folder(raw: &str) -> Result<PathBuf, String> {
    let text = raw.trim();
    if text.is_empty() {
        return Err("A folder is required.".to_owned());
    }
    if text.len() > MAX_PATH_LENGTH {
        return Err("Folder path is too long.".to_owned());
    }
    let folder = expand_user_path(text);
    if !folder.is_absolute() {
        return Err("Folder must be an absolute path.".to_owned());
    }
    // Symlink rejection must happen before resolution: `resolve_non_strict`
    // dereferences links, so checking the resolved path can never see one.
    if folder
        .symlink_metadata()
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err("Folder must not be a symlink.".to_owned());
    }
    if let Some(comp) = user_symlink_component(&folder) {
        return Err(format!(
            "Folder path may not contain symlinks: {}",
            comp.display()
        ));
    }
    let resolved = resolve_non_strict(&folder);
    if resolved.parent().is_none() {
        return Err("The filesystem root is not a repair folder.".to_owned());
    }
    if !resolved.is_dir() {
        return Err("Folder does not exist.".to_owned());
    }
    Ok(resolved)
}

pub fn scan_missing_paths(
    state: &Value,
    include_media: bool,
    limit: usize,
    game_ids: Option<&HashSet<String>>,
) -> Value {
    let mut items = Vec::new();
    let mut truncated = false;
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let fields: &[&str] = if include_media {
        REPAIR_FIELDS
    } else {
        &["path"]
    };

    for (index, game) in games.iter().enumerate() {
        if !game.is_object() {
            continue;
        }
        let gid = game.get("game_id").and_then(Value::as_str).unwrap_or("");
        if let Some(filter) = game_ids
            && !filter.contains(gid)
        {
            continue;
        }
        let name = game.get("name").and_then(Value::as_str).unwrap_or("");
        let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
        for field in fields {
            let raw = game
                .get(*field)
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if raw.is_empty() {
                continue;
            }
            // A directory-valued `path` is a valid game record (macOS `.app`
            // bundles, PS3/Wii U/Switch folder dumps); only media fields must
            // name an actual file.
            let expanded = expand_user_path(raw);
            let present = if *field == "path" {
                expanded.exists()
            } else {
                expanded.is_file()
            };
            if present {
                continue;
            }
            if items.len() >= limit {
                truncated = true;
                break;
            }
            items.push(json!({
                "id": index,
                "game_id": gid,
                "name": name,
                "platform": platform,
                "field": field,
                "path": raw,
                "kind": if *field == "path" { KIND_GAME } else { KIND_MEDIA },
            }));
        }
        if truncated {
            break;
        }
    }
    json!({
        "items": items,
        "count": items.len(),
        "truncated": truncated,
    })
}

pub fn scan_candidates(folder: &str, limit: usize, max_depth: usize) -> Result<Vec<Value>, String> {
    let root = resolve_folder(folder)?;
    let mut candidates = Vec::new();
    let mut queue = VecDeque::new();
    queue.push_back((root.clone(), 0usize));
    while let Some((dir, depth)) = queue.pop_front() {
        if candidates.len() >= limit {
            break;
        }
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        let mut entries: Vec<(String, PathBuf)> = rd
            .flatten()
            .filter_map(|e| {
                let n = e.file_name().to_str()?.to_owned();
                Some((n, e.path()))
            })
            .collect();
        entries.sort_by(|a, b| a.0.cmp(&b.0));
        for (name, path) in entries {
            if candidates.len() >= limit {
                break;
            }
            if name.starts_with('.') {
                continue;
            }
            let Ok(meta) = fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.file_type().is_symlink() {
                continue;
            }
            if meta.is_dir() {
                if depth < max_depth {
                    queue.push_back((path, depth + 1));
                }
                continue;
            }
            if !meta.is_file() {
                continue;
            }
            let rel = path
                .strip_prefix(&root)
                .ok()
                .map(|p| p.to_string_lossy().into_owned())
                .unwrap_or_else(|| name.clone());
            candidates.push(json!({
                "path": path.to_string_lossy(),
                "name": name,
                "size": meta.len(),
                "relative": rel,
            }));
        }
    }
    Ok(candidates)
}

/// Matching keys for a missing item: its basename, plus (for game records only)
/// the stem used as a weaker fallback when no candidate shares the exact name.
fn match_keys(item: &Value) -> (String, Option<String>) {
    let raw_path = item.get("path").and_then(Value::as_str).unwrap_or("");
    let missing = Path::new(raw_path)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase();
    if missing.is_empty() {
        return (String::new(), None);
    }
    if item.get("kind").and_then(Value::as_str) != Some(KIND_GAME) {
        return (missing, None);
    }
    let stem = Path::new(&missing)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase();
    let stem = (!stem.is_empty() && stem != missing).then_some(stem);
    (missing, stem)
}

pub fn plan_repair(
    items: &[Value],
    candidates: &[Value],
    fields: Option<&HashSet<String>>,
) -> Value {
    // Exact basenames and stems are indexed separately: folding both into one
    // map turned an unambiguous `game.sfc` into "ambiguous" as soon as the
    // folder also held `game.srm` (same stem, different file). Non-ROM sidecar
    // suffixes are excluded from `by_stem` to match `pkg/parity/parity_repair.py`.
    const NON_ROM_SUFFIXES: &[&str] = &[
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".srm", ".sav", ".state", ".sta",
        ".nv", ".hi", ".mem", ".txt", ".nfo", ".md", ".pdf", ".json", ".xml", ".cfg", ".ini",
        ".log",
    ];
    let mut by_name: HashMap<String, Vec<&Value>> = HashMap::new();
    let mut by_stem: HashMap<String, Vec<&Value>> = HashMap::new();
    for cand in candidates {
        let Some(name_raw) = cand
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        let name = name_raw.to_lowercase();
        let suffix = Path::new(&name)
            .extension()
            .and_then(|s| s.to_str())
            .map(|s| format!(".{}", s.to_lowercase()))
            .unwrap_or_default();
        let stem = Path::new(&name)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_lowercase();
        by_name.entry(name).or_default().push(cand);
        if !stem.is_empty() && !NON_ROM_SUFFIXES.contains(&suffix.as_str()) {
            by_stem.entry(stem).or_default().push(cand);
        }
    }

    let mut matches = Vec::new();
    let mut ambiguous = Vec::new();
    let mut unmatched = Vec::new();
    for item in items {
        if !item.is_object() {
            continue;
        }
        let field = item.get("field").and_then(Value::as_str).unwrap_or("");
        if let Some(allowed) = fields
            && !allowed.contains(field)
        {
            continue;
        }
        let row = json!({
            "id": item.get("id").cloned().unwrap_or(Value::Null),
            "game_id": item.get("game_id").cloned().unwrap_or(Value::Null),
            "name": item.get("name").cloned().unwrap_or(Value::Null),
            "platform": item.get("platform").cloned().unwrap_or(Value::Null),
            "field": field,
            "kind": item.get("kind").cloned().unwrap_or(Value::Null),
            "from": item.get("path").cloned().unwrap_or(Value::Null),
        });
        let (missing_name, missing_stem) = match_keys(item);
        let mut choices: Vec<&Value> = Vec::new();
        let mut seen_paths: HashSet<&str> = HashSet::new();
        // Exact filename matches win; only fall back to stem matches when no
        // candidate carries the missing name.
        let index = if missing_name.is_empty() {
            None
        } else if by_name.contains_key(&missing_name) {
            by_name.get(&missing_name)
        } else {
            missing_stem.as_ref().and_then(|stem| by_stem.get(stem))
        };
        if let Some(cands) = index {
            for c in cands {
                let cp = c.get("path").and_then(Value::as_str).unwrap_or("");
                if seen_paths.insert(cp) {
                    choices.push(*c);
                }
            }
        }
        choices.sort_by(|a, b| {
            let ra = a.get("relative").and_then(Value::as_str).unwrap_or("");
            let rb = b.get("relative").and_then(Value::as_str).unwrap_or("");
            ra.len().cmp(&rb.len()).then_with(|| ra.cmp(rb))
        });
        if choices.is_empty() {
            unmatched.push(row);
        } else if choices.len() == 1 {
            let mut m = row.as_object().cloned().unwrap_or_default();
            m.insert("path".into(), choices[0]["path"].clone());
            m.insert(
                "size".into(),
                choices[0].get("size").cloned().unwrap_or_else(|| json!(0)),
            );
            m.insert(
                "relative".into(),
                choices[0]
                    .get("relative")
                    .cloned()
                    .unwrap_or_else(|| json!("")),
            );
            matches.push(Value::Object(m));
        } else {
            let mut a = row.as_object().cloned().unwrap_or_default();
            let top: Vec<Value> = choices
                .into_iter()
                .take(MAX_AMBIGUOUS_CHOICES)
                .map(|c| {
                    json!({
                        "path": c["path"],
                        "relative": c.get("relative").cloned().unwrap_or_else(|| json!("")),
                        "size": c.get("size").cloned().unwrap_or_else(|| json!(0)),
                    })
                })
                .collect();
            a.insert("choices".into(), Value::Array(top));
            ambiguous.push(Value::Object(a));
        }
    }
    json!({
        "matches": matches,
        "ambiguous": ambiguous,
        "unmatched": unmatched,
        "counts": {
            "matched": matches.len(),
            "ambiguous": ambiguous.len(),
            "unmatched": unmatched.len(),
        },
    })
}

pub fn apply_repair(
    state: &mut Value,
    matches: &[Value],
    selection: Option<&[Value]>,
) -> Result<Value, String> {
    let mut selected_ids: Option<HashSet<usize>> = None;
    let mut selected_pairs: Option<HashSet<(usize, String)>> = None;
    if let Some(sel) = selection {
        let mut ids = HashSet::new();
        let mut pairs = HashSet::new();
        for v in sel {
            if let Some(arr) = v.as_array()
                && arr.len() == 2
                && let Some(idx) = arr[0].as_u64()
            {
                pairs.insert((idx as usize, arr[1].as_str().unwrap_or("").to_owned()));
            } else if let Some(idx) = v.as_u64() {
                ids.insert(idx as usize);
            } else if let Some(s) = v.as_str()
                && let Ok(idx) = s.parse::<usize>()
            {
                ids.insert(idx);
            }
        }
        selected_ids = Some(ids);
        selected_pairs = Some(pairs);
    }

    let Some(games) = state.get_mut("games").and_then(Value::as_array_mut) else {
        return Err("State has no games list.".to_owned());
    };
    let mut updated = 0usize;
    let mut skipped = Vec::new();
    let mut applied = Vec::new();

    for row in matches {
        if !row.is_object() {
            continue;
        }
        let Some(index) = row.get("id").and_then(Value::as_u64).map(|n| n as usize) else {
            skipped.push(json!({"reason": "invalid_id", "row": row}));
            continue;
        };
        let field = row.get("field").and_then(Value::as_str).unwrap_or("");
        if !REPAIR_FIELDS.contains(&field) {
            skipped.push(json!({"reason": "invalid_field", "id": index, "field": field}));
            continue;
        }
        if let Some(ref pairs) = selected_pairs
            && !pairs.contains(&(index, field.to_owned()))
            && !selected_ids
                .as_ref()
                .is_some_and(|ids| ids.contains(&index))
        {
            continue;
        }
        let Some(game) = games.get_mut(index).and_then(Value::as_object_mut) else {
            skipped.push(json!({"reason": "missing_game", "id": index, "field": field}));
            continue;
        };
        let expected_id = row.get("game_id").and_then(Value::as_str).unwrap_or("");
        let actual_id = game.get("game_id").and_then(Value::as_str).unwrap_or("");
        if !expected_id.is_empty() && actual_id != expected_id {
            skipped.push(json!({"reason": "stale_game", "id": index, "field": field}));
            continue;
        }
        let target_raw = row.get("path").and_then(Value::as_str).unwrap_or("");
        let target = expand_user_path(target_raw);
        if !target.is_file() {
            skipped.push(json!({
                "reason": "missing_target",
                "id": index,
                "field": field,
                "path": target.to_string_lossy(),
            }));
            continue;
        }
        let current = game
            .get(field)
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned();
        let from_val = row.get("from").and_then(Value::as_str).unwrap_or("").trim();
        // Compare stripped values and only when the preview named one: a padded
        // `" /old/a.rom "` never matched its own preview row, and a field the
        // user cleared to "" skipped the check and was overwritten (PP-236).
        if !from_val.is_empty() && current != from_val {
            skipped.push(json!({"reason": "changed_since_preview", "id": index, "field": field}));
            continue;
        }
        let target_str = target.to_string_lossy().into_owned();
        if current == target_str {
            continue;
        }
        game.insert(field.to_owned(), Value::String(target_str.clone()));
        updated += 1;
        applied.push(json!({
            "id": index,
            "game_id": expected_id,
            "field": field,
            "path": target_str,
        }));
    }
    Ok(json!({
        "updated": updated,
        "skipped": skipped,
        "applied": applied,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    #[test]
    fn resolve_folder_rejects_symlinks_before_resolving() {
        let tmp = tempfile::tempdir().unwrap();
        let real = tmp.path().join("real");
        fs::create_dir_all(&real).unwrap();
        let link = tmp.path().join("link");
        std::os::unix::fs::symlink(&real, &link).unwrap();

        let err = resolve_folder(&link.to_string_lossy()).expect_err("symlink must be rejected");
        assert!(err.contains("symlink"), "unexpected error: {err}");

        // A real directory still resolves.
        assert_eq!(
            resolve_folder(&real.to_string_lossy()).unwrap(),
            resolve_non_strict(&real)
        );
    }

    #[test]
    fn a_directory_based_game_record_is_not_reported_missing() {
        let tmp = tempfile::tempdir().unwrap();
        // A macOS `.app` bundle / folder dump is a directory, not a file.
        let bundle = tmp.path().join("Game.app");
        fs::create_dir_all(&bundle).unwrap();
        let cover = tmp.path().join("cover.png");
        fs::write(&cover, b"png").unwrap();
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Bundle", "platform": "macOS",
                 "path": bundle.to_string_lossy(), "cover": cover.to_string_lossy()},
            ]
        });
        let scan = scan_missing_paths(&state, true, 50, None);
        assert_eq!(scan["count"], 0, "scan={scan}");
    }

    #[test]
    fn a_missing_game_path_still_reports_and_media_requires_a_file() {
        let tmp = tempfile::tempdir().unwrap();
        let dir_as_media = tmp.path().join("covers");
        fs::create_dir_all(&dir_as_media).unwrap();
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Gone", "platform": "PC",
                 "path": tmp.path().join("gone.rom").to_string_lossy(),
                 "cover": dir_as_media.to_string_lossy()},
            ]
        });
        let scan = scan_missing_paths(&state, true, 50, None);
        let fields: Vec<&str> = scan["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|row| row["field"].as_str())
            .collect();
        assert_eq!(fields, vec!["path", "cover"], "scan={scan}");
    }

    #[test]
    fn an_exact_filename_match_is_not_made_ambiguous_by_a_shared_stem() {
        let dir = Path::new("/roms");
        let candidates = vec![
            json!({"path": "/roms/game.sfc", "name": "game.sfc", "size": 4, "relative": "game.sfc"}),
            json!({"path": "/roms/game.srm", "name": "game.srm", "size": 4, "relative": "game.srm"}),
            json!({"path": "/roms/game.png", "name": "game.png", "size": 4, "relative": "game.png"}),
        ];
        let items = vec![json!({
            "id": 0,
            "game_id": "g1",
            "name": "Game",
            "platform": "SNES",
            "field": "path",
            "path": dir.join("game.sfc").to_string_lossy(),
            "kind": KIND_GAME,
        })];
        let plan = plan_repair(&items, &candidates, None);
        assert_eq!(plan["counts"]["matched"], 1, "plan={plan}");
        assert_eq!(plan["counts"]["ambiguous"], 0, "plan={plan}");
        assert_eq!(plan["matches"][0]["path"].as_str(), Some("/roms/game.sfc"));
    }

    #[test]
    fn a_stem_match_still_works_when_no_exact_name_exists() {
        let candidates = vec![json!({
            "path": "/roms/quake.iso",
            "name": "quake.iso",
            "size": 8,
            "relative": "quake.iso",
        })];
        let items = vec![json!({
            "id": 0,
            "game_id": "g1",
            "name": "Quake",
            "platform": "PC",
            "field": "path",
            "path": "/old/quake.exe",
            "kind": KIND_GAME,
        })];
        let plan = plan_repair(&items, &candidates, None);
        assert_eq!(plan["counts"]["matched"], 1, "plan={plan}");
        assert_eq!(plan["matches"][0]["path"].as_str(), Some("/roms/quake.iso"));
    }

    #[test]
    fn non_rom_sidecars_are_excluded_from_stem_fallback() {
        let candidates = vec![
            json!({"path": "/roms/zelda.png", "name": "zelda.png", "size": 4, "relative": "zelda.png"}),
            json!({"path": "/roms/zelda.srm", "name": "zelda.srm", "size": 4, "relative": "zelda.srm"}),
            json!({"path": "/roms/zelda.sav", "name": "zelda.sav", "size": 4, "relative": "zelda.sav"}),
            json!({"path": "/roms/zelda.state", "name": "zelda.state", "size": 4, "relative": "zelda.state"}),
            json!({"path": "/roms/zelda.txt", "name": "zelda.txt", "size": 4, "relative": "zelda.txt"}),
            json!({"path": "/roms/zelda.json", "name": "zelda.json", "size": 4, "relative": "zelda.json"}),
        ];
        let items = vec![json!({
            "id": 0,
            "game_id": "g1",
            "name": "Zelda",
            "platform": "SNES",
            "field": "path",
            "path": "/old/zelda.sfc",
            "kind": KIND_GAME,
        })];
        let plan = plan_repair(&items, &candidates, None);
        assert_eq!(plan["counts"]["matched"], 0, "plan={plan}");
        assert_eq!(plan["counts"]["unmatched"], 1, "plan={plan}");
    }
}
