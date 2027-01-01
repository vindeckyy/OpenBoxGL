//! Multi-platform folder scanning, M3U/CUE parsing, ROM ranking, ScummVM/RPCS3/Vita3K,
//! BIOS dependency hints, and profile discovery (`pkg/parity/parity_import.py`).

use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use openbox_core::ApiError;
use openbox_emulators::{
    Adapter, build_adapter_argv, build_platform_by_extension, build_platform_emulators,
    detect_adapter_prefix, load_adapters, match_extension, parse_yaml_def, stem_for_extension,
};
use openbox_io::atomic_write_text;
use openbox_platform::{
    IS_MACOS, IS_WINDOWS, display_name_for_file, expand_user, home_dir, join_command,
    resolve_non_strict, which,
};
use regex::Regex;
use serde_json::{Value, json};

use crate::bulk_edit::{pick_best_rom, rank_rom_group, resolve_vita_title};
use crate::rom_detect::{DetectOptions, detect_rom_platform, detect_sheet_target};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FolderImportProgress {
    pub phase: String,
    pub source_path: String,
    pub current_path: String,
    pub current_title: String,
    pub current: usize,
    pub total: usize,
}

pub const BASE_EXTENSIONS: &[&str] = &[
    ".sh",
    ".appimage",
    ".exe",
    ".bat",
    ".cmd",
    ".lnk",
    ".iso",
    ".rom",
    ".nes",
    ".sfc",
    ".smc",
    ".gba",
    ".gb",
    ".gbc",
    ".zip",
    ".7z",
    ".rar",
    ".m3u",
    ".cue",
    ".chd",
    ".wbfs",
    ".rvz",
    ".n64",
    ".z64",
    ".v64",
    ".nds",
    ".3ds",
    ".cia",
    ".pbp",
    ".vpk",
    ".xci",
    ".nsp",
    ".wad",
    ".ciso",
    ".gcm",
    ".gcz",
    ".wia",
    ".dol",
    ".elf",
    ".xex",
];

pub const PLATFORM_BY_EXTENSION_EXTRA: &[(&str, &str)] = &[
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
    (".cia", "Nintendo 3DS"),
    (".wbfs", "Wii"),
    (".rvz", "GameCube"),
    (".gcm", "GameCube"),
    (".gcz", "GameCube"),
    (".wia", "Wii"),
    (".wad", "WiiWare"),
    (".pbp", "PSP"),
    (".vpk", "PlayStation Vita"),
    (".xci", "Nintendo Switch"),
    (".nsp", "Nintendo Switch"),
    (".chd", "Disc image"),
    (".cue", "Disc image"),
    (".ciso", "Disc image"),
    (".xex", "Xbox 360"),
    (".iso", "Disc image"),
    (".m3u", "Disc image"),
];

static DISC_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)[\s._-]*(?:\(|\[)?(?:disc|disk|cd|dvd|side)\s*([0-9a-d]+)(?:\s+of\s+\d+)?(?:\)|\])?\s*$")
        .expect("valid disc regex")
});
static CUE_FILE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)FILE\s+["']?([^"']+)["']?\s+(\w+)"#).expect("valid cue regex")
});
static ROM_TAGS_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\(.*?\)|\[.*?\]").expect("valid rom tags regex"));
static NON_ALPHANUM_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[^a-z0-9]+").expect("valid non alphanum regex"));
static RPCS3_ABS_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:/|~|[A-Za-z]:[\\/])").expect("valid rpcs3 abs regex"));

pub fn platform_by_extension(adapters: &[Adapter]) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for (ext, plat) in [
        (".nes", "NES"),
        (".sfc", "SNES"),
        (".smc", "SNES"),
        (".gba", "Game Boy Advance"),
        (".gb", "Game Boy"),
        (".gbc", "Game Boy Color"),
        (".iso", "Disc image"),
    ] {
        map.insert(ext.to_owned(), plat.to_owned());
    }
    for (ext, plat) in build_platform_by_extension(adapters) {
        map.insert(ext, plat);
    }
    for &(ext, plat) in PLATFORM_BY_EXTENSION_EXTRA {
        map.insert(ext.to_owned(), plat.to_owned());
    }
    map
}

pub fn extensions_set(adapters: &[Adapter]) -> HashSet<String> {
    let mut set: HashSet<String> = BASE_EXTENSIONS.iter().map(|s| (*s).to_owned()).collect();
    for ext in build_platform_by_extension(adapters).into_keys() {
        if ext.starts_with('.') {
            set.insert(ext);
        } else {
            set.insert(format!(".{ext}"));
        }
    }
    set
}

pub fn recommend_emulators(platform: &str, adapters: &[Adapter]) -> Vec<Value> {
    let map = build_platform_emulators(adapters);
    map.get(platform)
        .map(|items| {
            items
                .iter()
                .map(|(app_id, name)| {
                    json!({
                        "app_id": app_id,
                        "name": name,
                        "platform": platform,
                    })
                })
                .collect()
        })
        .unwrap_or_default()
}

pub fn generate_m3u(disc_paths: &[PathBuf], output_path: &Path) -> std::io::Result<PathBuf> {
    let parent = output_path.parent().unwrap_or_else(|| Path::new("."));
    let mut lines = Vec::new();
    for path in disc_paths {
        match path.strip_prefix(parent) {
            Ok(rel) => lines.push(rel.to_string_lossy().into_owned()),
            Err(_) => lines.push(path.to_string_lossy().into_owned()),
        }
    }
    atomic_write_text(output_path, &format!("{}\n", lines.join("\n")), 0o600)?;
    Ok(output_path.to_path_buf())
}

/// Does the playlist at `path` already list exactly these discs?
///
/// Both sides go through `sheet_reference`/`canonical_or_resolve`, so relative entries,
/// absolute entries, and Windows-style separators compare equal to the scanned paths.
fn playlist_covers(path: &Path, group: &[PathBuf]) -> bool {
    let listed = parse_m3u(path);
    if listed.len() != group.len() {
        return false;
    }
    let expected: Vec<PathBuf> = group.iter().map(|p| canonical_or_resolve(p)).collect();
    listed
        .iter()
        .all(|entry| expected.iter().any(|want| want == entry))
}

fn write_m3u_playlist(
    group: &[PathBuf],
    base: &str,
    m3u_dir: Option<&Path>,
    data_dir: &Path,
) -> Option<PathBuf> {
    let mut targets = Vec::new();
    if let Some(d) = m3u_dir {
        targets.push(d.to_path_buf());
    } else if let Some(p) = group[0].parent() {
        targets.push(p.to_path_buf());
    }
    let generated = data_dir.join("generated");
    if !targets.contains(&generated) {
        targets.push(generated.clone());
    }
    for dir in targets {
        let candidate = dir.join(format!("{base}.m3u"));
        if candidate.exists() {
            // `data_dir/generated` is ours: when the ROM folder is read-only that is
            // where the playlist landed, and the next scan (which only walks the ROM
            // folder) finds the same discs again. Reusing the playlist keeps the
            // imported path stable; returning `None` fell back to Disc 1 and imported
            // the game a second time (RH-192).
            if dir == generated && playlist_covers(&candidate, group) {
                return Some(candidate);
            }
            return None;
        }
        if fs::create_dir_all(&dir).is_ok()
            && let Ok(written) = generate_m3u(group, &candidate)
        {
            return Some(written);
        }
    }
    None
}

/// Resolve one M3U/CUE reference against the sheet's folder.
///
/// Relative *and* absolute references are canonicalized. An absolute one used to
/// be returned verbatim while the scan compares resolved paths, so on macOS
/// (`/var` -> `/private/var`) or a symlinked ROM folder the sheet's target never
/// matched and every disc it named imported a second time.
///
/// A sheet authored on Windows names its targets with `\`, which POSIX keeps as
/// a literal character rather than a separator. The translated spelling is used
/// when the literal one names nothing, so a file that really contains a
/// backslash still wins.
fn sheet_reference(parent: &Path, raw: &str) -> PathBuf {
    let literal = parent.join(raw);
    if !cfg!(windows) && raw.contains('\\') && !literal.exists() {
        return canonical_or_resolve(&parent.join(raw.replace('\\', "/")));
    }
    canonical_or_resolve(&literal)
}

fn canonical_or_resolve(path: &Path) -> PathBuf {
    fs::canonicalize(path).unwrap_or_else(|_| resolve_non_strict(path))
}

/// Write `<base>.m3u` into `directory` under a name no other file uses.
///
/// The Setup Center commits multi-disc playlists straight into the generated
/// directory, so a playlist the user already has -- or a second game in the same
/// commit with the same base name -- must not be overwritten: `Game (2).m3u` is
/// used instead. Returns the written path.
pub fn write_unique_m3u(discs: &[PathBuf], base: &str, directory: &Path) -> Option<PathBuf> {
    if fs::create_dir_all(directory).is_err() {
        return None;
    }
    let stem = {
        let cleaned: String = base
            .chars()
            .map(|c| if "/\\:*?\"<>|".contains(c) { ' ' } else { c })
            .collect();
        let trimmed = cleaned.trim_matches(|c: char| c == ' ' || c == '.');
        if trimmed.is_empty() {
            "playlist".to_owned()
        } else {
            trimmed.to_owned()
        }
    };
    for index in 1..1000 {
        let name = if index == 1 {
            format!("{stem}.m3u")
        } else {
            format!("{stem} ({index}).m3u")
        };
        let candidate = directory.join(name);
        if candidate.exists() {
            continue;
        }
        return generate_m3u(discs, &candidate).ok();
    }
    None
}

pub fn parse_m3u(m3u_path: &Path) -> Vec<PathBuf> {
    let Ok(content) = fs::read_to_string(m3u_path) else {
        return Vec::new();
    };
    let parent = m3u_path.parent().unwrap_or_else(|| Path::new("."));
    let mut entries = Vec::new();
    for line in content.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        entries.push(sheet_reference(parent, trimmed));
    }
    entries
}

pub fn parse_cue(cue_path: &Path) -> Vec<PathBuf> {
    let Ok(content) = fs::read_to_string(cue_path) else {
        return Vec::new();
    };
    let parent = cue_path.parent().unwrap_or_else(|| Path::new("."));
    let mut entries = Vec::new();
    for cap in CUE_FILE_RE.captures_iter(&content) {
        if let Some(m) = cap.get(1) {
            let filename = m.as_str().trim();
            if filename.is_empty() {
                continue;
            }
            entries.push(sheet_reference(parent, filename));
        }
    }
    entries
}

/// Sort key ordering `Disk 2` before `Disk 10`.
///
/// Numeric runs compare by value and text runs by their lowercased text, so
/// `Game (Disc 10).cue` never jumps ahead of `Game (Disc 2).cue` (PP-240).
fn natural_sort_key(name: &str) -> Vec<(u8, u64, String)> {
    let mut key: Vec<(u8, u64, String)> = Vec::new();
    let mut digits = String::new();
    let mut text = String::new();
    for ch in name.to_lowercase().chars() {
        if ch.is_ascii_digit() {
            if !text.is_empty() {
                key.push((1, 0, std::mem::take(&mut text)));
            }
            digits.push(ch);
            continue;
        }
        if !digits.is_empty() {
            let run = std::mem::take(&mut digits);
            match run.parse::<u64>() {
                Ok(value) => key.push((0, value, String::new())),
                // A run longer than u64 keeps comparing as text.
                Err(_) => text.push_str(&run),
            }
        }
        text.push(ch);
    }
    if !digits.is_empty() {
        match digits.parse::<u64>() {
            Ok(value) => key.push((0, value, String::new())),
            Err(_) => text.push_str(&digits),
        }
    }
    if !text.is_empty() {
        key.push((1, 0, text));
    }
    key
}

fn disc_match_start(stem: &str) -> Option<usize> {
    let m = DISC_RE.find(stem)?;
    let matched = m.as_str();
    let lower = matched.to_lowercase();
    for kw in ["disc", "disk", "cd", "dvd", "side"] {
        if let Some(pos) = lower.find(kw) {
            let abs_pos = m.start() + pos;
            if abs_pos > 0 {
                let prev = stem[..abs_pos].chars().next_back().unwrap_or(' ');
                if prev.is_ascii_alphanumeric() {
                    return None;
                }
            }
            return Some(m.start());
        }
    }
    None
}

pub fn disc_base(path: &Path) -> String {
    let stem = path.file_stem().and_then(|s| s.to_str()).unwrap_or("");
    let cleaned = match disc_match_start(stem) {
        Some(idx) => stem[..idx].trim_matches(|c: char| " ._-\t".contains(c)),
        None => stem,
    };
    let target = if cleaned.is_empty() { stem } else { cleaned };
    display_name_for_file(target)
}

pub fn group_multi_disc(paths: &[PathBuf]) -> Vec<Vec<PathBuf>> {
    let mut groups: HashMap<(PathBuf, String, String), Vec<PathBuf>> = HashMap::new();
    let mut group_order: Vec<(PathBuf, String, String)> = Vec::new();
    let mut singles: Vec<PathBuf> = Vec::new();
    for path in paths {
        let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let (stem, suffix) = match name.rfind('.') {
            Some(idx) => (&name[..idx], name[idx..].to_lowercase()),
            None => (name, String::new()),
        };
        if let Some(start) = disc_match_start(stem) {
            let base = {
                let b = stem[..start]
                    .trim_matches(|c: char| " ._-\t".contains(c))
                    .to_lowercase();
                if b.is_empty() { stem.to_lowercase() } else { b }
            };
            let key = (
                path.parent().unwrap_or_else(|| Path::new("")).to_path_buf(),
                base,
                suffix,
            );
            if !groups.contains_key(&key) {
                group_order.push(key.clone());
            }
            groups.entry(key).or_default().push(path.clone());
        } else {
            singles.push(path.clone());
        }
    }
    let mut result = Vec::new();
    for key in group_order {
        if let Some(mut items) = groups.remove(&key) {
            if items.len() > 1 {
                // Natural order: `Disk 10` sorted before `Disk 2`, so a 10+ disc
                // set's playlist listed the discs out of order (PP-240).
                items.sort_by_cached_key(|p| {
                    natural_sort_key(p.file_name().and_then(|n| n.to_str()).unwrap_or(""))
                });
                result.push(items);
            } else {
                singles.extend(items);
            }
        }
    }
    for s in singles {
        result.push(vec![s]);
    }
    result
}

fn scan_directory(
    folder: &Path,
    extensions: &HashSet<String>,
    recursive: bool,
) -> Result<Vec<PathBuf>, ApiError> {
    if !folder.is_dir() {
        return Err(ApiError::bad_request(format!(
            "Folder does not exist: {}",
            folder.display()
        )));
    }
    let ext_set: HashSet<String> = extensions
        .iter()
        .map(|e| {
            let l = e.to_lowercase();
            if l.starts_with('.') {
                l
            } else {
                format!(".{l}")
            }
        })
        .collect();
    /*
     * The longest declared suffix wins, so a definition may declare a compound
     * extension ("p8.png") without every plain ".png" cover image in the tree
     * being imported as a ROM. Undotted, because that is what the matcher and
     * `extensions_set` use.
     */
    let declared: HashSet<String> = ext_set
        .iter()
        .map(|e| e.trim_start_matches('.').to_owned())
        .collect();
    let mut seen_dirs = HashSet::new();
    let real_root = fs::canonicalize(folder).unwrap_or_else(|_| folder.to_path_buf());
    seen_dirs.insert(real_root);
    let mut queue = VecDeque::new();
    queue.push_back(folder.to_path_buf());
    let mut found = Vec::new();
    while let Some(dir) = queue.pop_front() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.filter_map(Result::ok) {
            let path = entry.path();
            let Ok(ft) = entry.file_type() else {
                continue;
            };
            // `file_type()` describes the link itself, so a symlinked subdirectory
            // (`roms/snes -> /mnt/nas/snes`) was skipped while symlinked *files* were
            // followed. `seen_dirs` already canonicalizes, so following it is loop-safe
            // (RH-192).
            if ft.is_dir() || (ft.is_symlink() && path.is_dir()) {
                // `recursive == false` is "Top level only": the Setup Center asks
                // and sends the answer, so a subfolder must not be queued at all.
                if !recursive {
                    continue;
                }
                let real = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
                if seen_dirs.insert(real) {
                    queue.push_back(path);
                }
            } else if ft.is_file() || (ft.is_symlink() && path.is_file()) {
                let name = entry.file_name().to_string_lossy().into_owned();
                if match_extension(&name, &declared).is_some() {
                    found.push(path);
                }
            }
        }
    }
    found.sort_by(|a, b| {
        let pa = a.parent().map(|p| p.to_string_lossy()).unwrap_or_default();
        let pb = b.parent().map(|p| p.to_string_lossy()).unwrap_or_default();
        let na = a
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_lowercase();
        let nb = b
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("")
            .to_lowercase();
        pa.cmp(&pb).then_with(|| na.cmp(&nb))
    });
    Ok(found)
}

fn sheet_platform(
    sheet: &Path,
    platform_map: &HashMap<String, String>,
    fallback: &str,
    initial_targets: Option<&[PathBuf]>,
) -> String {
    let first_targets = initial_targets.map(|s| s.to_vec()).unwrap_or_else(|| {
        let ext = sheet
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_lowercase();
        if ext == "cue" {
            parse_cue(sheet)
        } else {
            parse_m3u(sheet)
        }
    });
    if let Some(detected) = detect_sheet_target(sheet, &first_targets, platform_map) {
        return detected;
    }
    let declared: HashSet<String> = platform_map
        .keys()
        .map(|extension| extension.trim_start_matches('.').to_owned())
        .collect();
    let mut pending: VecDeque<(PathBuf, Option<Vec<PathBuf>>)> = VecDeque::new();
    pending.push_back((sheet.to_path_buf(), Some(first_targets)));
    let mut seen = HashSet::new();
    while let Some((current, cur_targets)) = pending.pop_front() {
        if !seen.insert(current.clone()) {
            continue;
        }
        let targets = cur_targets.unwrap_or_else(|| {
            let ext = current
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("")
                .to_lowercase();
            if ext == "cue" {
                parse_cue(&current)
            } else {
                parse_m3u(&current)
            }
        });
        for target in targets {
            let file_name = target.file_name().and_then(|s| s.to_str()).unwrap_or("");
            let matched = match_extension(file_name, &declared);
            if !matches!(matched.as_deref(), Some("cue" | "m3u"))
                && let Some(mapped) = matched
                    .as_deref()
                    .and_then(|ext| platform_map.get(&format!(".{ext}")))
            {
                return mapped.clone();
            }
            if matches!(matched.as_deref(), Some("cue" | "m3u")) {
                pending.push_back((target, None));
            }
        }
    }
    fallback.to_owned()
}

fn clean_rom_title(name: &str) -> String {
    let cleaned = if name.contains('(') || name.contains('[') {
        ROM_TAGS_RE.replace_all(name, " ").into_owned()
    } else {
        name.to_owned()
    };
    let norm = NON_ALPHANUM_RE
        .replace_all(&cleaned.to_lowercase(), " ")
        .trim()
        .to_owned();
    if !norm.is_empty() {
        norm
    } else {
        NON_ALPHANUM_RE
            .replace_all(&name.to_lowercase(), " ")
            .trim()
            .to_owned()
    }
}

pub fn dedupe_ranked_imports(additions: Vec<Value>) -> Vec<Value> {
    let mut buckets: HashMap<(String, String), Vec<Value>> = HashMap::new();
    let mut order: Vec<(String, String)> = Vec::new();
    for item in additions {
        let name = item.get("name").and_then(Value::as_str).unwrap_or("");
        let platform = item
            .get("platform")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let key = (platform, clean_rom_title(name));
        if !buckets.contains_key(&key) {
            order.push(key.clone());
        }
        buckets.entry(key).or_default().push(item);
    }
    let mut result = Vec::new();
    for key in order {
        let Some(mut items) = buckets.remove(&key) else {
            continue;
        };
        if items.len() == 1 {
            result.push(items.remove(0));
            continue;
        }
        let paths: Vec<String> = items
            .iter()
            .filter_map(|e| e.get("path").and_then(Value::as_str).map(ToOwned::to_owned))
            .collect();
        let ranked = rank_rom_group(&paths);
        let best = ranked
            .first()
            .cloned()
            .or_else(|| paths.first().cloned())
            .unwrap_or_default();
        let pos = items
            .iter()
            .position(|e| e.get("path").and_then(Value::as_str) == Some(best.as_str()))
            .unwrap_or(0);
        let mut winner = items.swap_remove(pos);
        if let Some(m) = winner.as_object_mut() {
            m.insert(
                "version_candidates".into(),
                Value::Array(ranked.into_iter().map(Value::String).collect()),
            );
        }
        result.push(winner);
    }
    result
}

pub fn import_multi_platform(
    folder: &str,
    adapters: &[Adapter],
    write_m3u: bool,
    m3u_dir: Option<&Path>,
    data_dir: &Path,
    recursive: bool,
) -> Result<Vec<Value>, ApiError> {
    import_multi_platform_with_options(
        folder, adapters, write_m3u, m3u_dir, data_dir, recursive, true, None,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn import_multi_platform_with_options(
    folder: &str,
    adapters: &[Adapter],
    write_m3u: bool,
    m3u_dir: Option<&Path>,
    data_dir: &Path,
    recursive: bool,
    inspect_archives: bool,
    progress_cb: Option<&(dyn Fn(FolderImportProgress) + Sync)>,
) -> Result<Vec<Value>, ApiError> {
    let root = expand_user(Path::new(folder));
    let source_path = root.to_string_lossy().into_owned();
    if let Some(cb) = progress_cb {
        cb(FolderImportProgress {
            phase: "scanning".to_owned(),
            source_path: source_path.clone(),
            current_path: source_path.clone(),
            current_title: String::new(),
            current: 0,
            total: 0,
        });
    }
    let exts = extensions_set(adapters);
    let plat_map = platform_by_extension(adapters);
    let found = scan_directory(&root, &exts, recursive)?;

    let mut referenced: HashSet<String> = HashSet::new();
    let mut sheet_targets: HashMap<PathBuf, Vec<PathBuf>> = HashMap::new();
    for path in &found {
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| format!(".{}", e.to_lowercase()))
            .unwrap_or_default();
        let refs = if ext == ".m3u" {
            parse_m3u(path)
        } else if ext == ".cue" {
            parse_cue(path)
        } else {
            continue;
        };
        for r in &refs {
            referenced.insert(resolve_non_strict(r).to_string_lossy().into_owned());
        }
        sheet_targets.insert(path.clone(), refs);
    }

    let filtered: Vec<PathBuf> = if referenced.is_empty() {
        found
    } else {
        found
            .into_iter()
            .filter(|p| {
                let norm = if p.exists() {
                    fs::canonicalize(p).unwrap_or_else(|_| resolve_non_strict(p))
                } else {
                    resolve_non_strict(p)
                };
                !referenced.contains(&norm.to_string_lossy().into_owned())
            })
            .collect()
    };

    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let disc_groups = group_multi_disc(&filtered);
    let total = disc_groups.len();
    let mut additions = Vec::new();
    let opts = DetectOptions { inspect_archives };
    /*
     * Longest declared suffix first, so a compound extension ("p8.png") maps to
     * its platform while a plain ".png" cover image maps to nothing.
     */
    let declared_extensions: HashSet<String> = plat_map
        .keys()
        .map(|extension| extension.trim_start_matches('.').to_owned())
        .collect();
    for (idx, group) in disc_groups.into_iter().enumerate() {
        let (path, name) = if group.len() > 1 {
            let base = disc_base(&group[0]);
            let chosen = if write_m3u {
                if let Some(m3u) = write_m3u_playlist(&group, &base, m3u_dir, data_dir) {
                    sheet_targets.insert(m3u.clone(), group.clone());
                    m3u
                } else {
                    group[0].clone()
                }
            } else {
                group[0].clone()
            };
            (chosen, base)
        } else {
            let p = group[0].clone();
            let file_name = p
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_owned();
            /* "game.p8.png" is "game", not "game.p8". */
            let matched = match_extension(&file_name, &declared_extensions);
            let stem = stem_for_extension(&file_name, matched.as_deref());
            (p, display_name_for_file(&stem))
        };
        if let Some(cb) = progress_cb {
            cb(FolderImportProgress {
                phase: "detecting".to_owned(),
                source_path: source_path.clone(),
                current_path: path.to_string_lossy().into_owned(),
                current_title: name.clone(),
                current: idx + 1,
                total,
            });
        }
        let file_name = path.file_name().and_then(|s| s.to_str()).unwrap_or("");
        let matched = match_extension(file_name, &declared_extensions);
        let fallback_platform = matched
            .as_deref()
            .and_then(|ext| plat_map.get(&format!(".{ext}")))
            .cloned()
            .unwrap_or_else(|| "Imported".to_owned());
        let detected = detect_rom_platform(&path, &plat_map, opts);
        let mut platform = if !detected.platform.is_empty() {
            detected.platform.clone()
        } else if let Some(ref member) = detected.archive_member {
            let mext = openbox_emulators::defs::rom_detect::longest_or_last_extension(member);
            plat_map
                .get(&format!(".{mext}"))
                .cloned()
                .unwrap_or_else(|| fallback_platform.clone())
        } else {
            fallback_platform
        };
        if matches!(matched.as_deref(), Some("cue" | "m3u")) && detected.platform.is_empty() {
            platform = sheet_platform(
                &path,
                &plat_map,
                &platform,
                sheet_targets.get(&path).map(Vec::as_slice),
            );
        }
        let discs: Vec<Value> = if group.len() > 1 {
            group
                .iter()
                .map(|g| Value::String(g.to_string_lossy().into_owned()))
                .collect()
        } else {
            Vec::new()
        };
        let mut entry = json!({
            "name": name,
            "platform": platform,
            "genre": "",
            "path": path.to_string_lossy(),
            "added_at": now,
            "discs": discs,
        });
        if detected.extract_archive
            && let Some(member) = detected.archive_member
            && let Some(obj) = entry.as_object_mut()
        {
            obj.insert("archive_member".into(), Value::String(member));
            obj.insert("extract_archive".into(), Value::Bool(true));
        }
        additions.push(entry);
    }
    Ok(dedupe_ranked_imports(additions))
}

pub type RecommendationsMap = BTreeMap<String, Vec<Value>>;

pub fn import_with_emulator_choice(
    folder: &str,
    adapters: &[Adapter],
    chosen: &serde_json::Map<String, Value>,
    data_dir: &Path,
) -> Result<(Vec<Value>, RecommendationsMap), ApiError> {
    let candidates = import_multi_platform(folder, adapters, true, None, data_dir, true)?;
    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let mut additions = Vec::new();
    let mut recommendations = BTreeMap::new();
    for mut item in candidates {
        let platform = item
            .get("platform")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        recommendations
            .entry(platform.clone())
            .or_insert_with(|| recommend_emulators(&platform, adapters));
        if let Some(m) = item.as_object_mut() {
            if let Some(em) = chosen
                .get(&platform)
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                m.insert("recommended_emulator".into(), Value::String(em.to_owned()));
            }
            if let Some(Value::Array(versions)) = m.remove("version_candidates") {
                let paths: Vec<String> = versions
                    .into_iter()
                    .filter_map(|v| v.as_str().map(ToOwned::to_owned))
                    .collect();
                let best = pick_best_rom(&paths);
                if !best.is_empty() {
                    m.insert("path".into(), Value::String(best));
                }
            }
            m.insert("added_at".into(), Value::String(now.clone()));
        }
        additions.push(item);
    }
    Ok((additions, recommendations))
}

/// Import ScummVM's configured games.
///
/// `custom` is the folder (or `scummvm.ini`) the Setup Center prompts for; it is
/// tried first, because a portable install keeps its ini wherever the user likes.
pub fn import_scummvm(home: Option<&Path>, custom: Option<&Path>) -> Vec<Value> {
    let home = home
        .map(Path::to_path_buf)
        .or_else(home_dir)
        .unwrap_or_else(|| PathBuf::from("."));
    let mut ini_paths: Vec<PathBuf> = Vec::new();
    if let Some(raw) = custom {
        let expanded = expand_user(raw);
        if expanded
            .extension()
            .and_then(|e| e.to_str())
            .is_some_and(|e| e.eq_ignore_ascii_case("ini"))
        {
            ini_paths.push(expanded);
        } else {
            ini_paths.push(expanded.join("scummvm.ini"));
            ini_paths.push(expanded.join(".config/scummvm/scummvm.ini"));
        }
    }
    ini_paths.push(home.join(".config/scummvm/scummvm.ini"));
    ini_paths.push(home.join(".var/app/org.scummvm.ScummVM/config/scummvm/scummvm.ini"));
    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let mut games = Vec::new();
    for ini_path in ini_paths {
        let Ok(text) = fs::read_to_string(&ini_path) else {
            continue;
        };
        let mut sections: Vec<(String, HashMap<String, String>)> = Vec::new();
        for line in text.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') || trimmed.starts_with(';') {
                continue;
            }
            if trimmed.starts_with('[') && trimmed.ends_with(']') {
                let sec = trimmed[1..trimmed.len() - 1].trim().to_owned();
                sections.push((sec, HashMap::new()));
            } else if let Some((k, v)) = trimmed.split_once('=')
                && let Some((_, map)) = sections.last_mut()
            {
                map.insert(k.trim().to_lowercase(), v.trim().to_owned());
            }
        }
        for (section, map) in sections {
            if matches!(section.as_str(), "scummvm" | "cloud") || section.is_empty() {
                continue;
            }
            let desc = map
                .get("description")
                .filter(|s| !s.is_empty())
                .cloned()
                .unwrap_or_else(|| section.clone());
            let path = map
                .get("path")
                .filter(|s| !s.is_empty())
                .cloned()
                .unwrap_or_else(|| ini_path.to_string_lossy().into_owned());
            games.push(json!({
                "name": desc,
                "platform": "ScummVM",
                "genre": "Adventure",
                "path": path,
                // `join_command` quotes the target: a section name with a space or a
                // quote used to split into several arguments (or inject `scummvm` flags).
                "launch": join_command(&[
                    "scummvm".to_owned(),
                    "--".to_owned(),
                    section.clone()
                ]),
                "source": "scummvm",
                "scummvm_id": section,
                "added_at": now,
            }));
        }
        if !games.is_empty() {
            break;
        }
    }
    games
}

/// The `TITLE` in a PSP/PS3/Vita `PARAM.SFO`, or `fallback`.
///
/// The default fallback used to be the containing folder's name, which is right
/// for RPCS3 (`<game>/PARAM.SFO`) but wrong for Vita3K: its manifest lives at
/// `<game>/sce_sys/param.sfo`, so the parent is literally `"sce_sys"` -- a title
/// no one wants, and one that also hid the real folder name from the title
/// resolver. Callers pass the game folder explicitly.
fn read_sfo_title(param_sfo: &Path, fallback: &str) -> String {
    let fallback = fallback.to_owned();
    let Ok(data) = fs::read(param_sfo) else {
        return fallback;
    };
    if data.len() < 20 || &data[0..4] != b"\x00PSF" {
        return fallback;
    }
    // `STITLE` is the short/localised title Vita and PS3 SFOs fall back to; a manifest
    // that only carries `STITLE` used to yield no name at all.
    let mut short_title: Option<String> = None;
    let key_table = u32::from_le_bytes([data[8], data[9], data[10], data[11]]) as usize;
    let data_table = u32::from_le_bytes([data[12], data[13], data[14], data[15]]) as usize;
    let entry_count = u32::from_le_bytes([data[16], data[17], data[18], data[19]]) as usize;
    for i in 0..entry_count {
        let off = 20 + i * 16;
        if off + 16 > data.len() {
            break;
        }
        let key_offset = u16::from_le_bytes([data[off], data[off + 1]]) as usize;
        let data_fmt = u16::from_le_bytes([data[off + 2], data[off + 3]]);
        let data_len =
            u32::from_le_bytes([data[off + 4], data[off + 5], data[off + 6], data[off + 7]])
                as usize;
        let data_offset = u32::from_le_bytes([
            data[off + 12],
            data[off + 13],
            data[off + 14],
            data[off + 15],
        ]) as usize;
        let kstart = key_table.saturating_add(key_offset);
        if kstart >= data.len() {
            continue;
        }
        let kslice = &data[kstart..];
        let kend = kslice.iter().position(|&b| b == 0).unwrap_or(kslice.len());
        let key = String::from_utf8_lossy(&kslice[..kend]);
        if matches!(key.as_ref(), "TITLE" | "STITLE") && matches!(data_fmt, 0x0204 | 0x0402) {
            let dstart = data_table.saturating_add(data_offset);
            let dend = dstart.saturating_add(data_len).min(data.len());
            if dstart < dend {
                let dslice = &data[dstart..dend];
                let dzero = dslice.iter().position(|&b| b == 0).unwrap_or(dslice.len());
                let raw = String::from_utf8_lossy(&dslice[..dzero]);
                // PS3/Vita SFOs embed newlines to wrap a long title; a game name
                // is one line, and the line breaks reached the library verbatim.
                let value = raw.replace(['\r', '\n'], " ").trim().to_owned();
                if !value.is_empty() {
                    if key == "TITLE" {
                        return value;
                    }
                    short_title = Some(value);
                }
            }
        }
    }
    short_title.unwrap_or(fallback)
}

fn rpcs3_looks_like_path(text: &str) -> bool {
    RPCS3_ABS_RE.is_match(text.trim())
}

fn rpcs3_path_value(val: &Value) -> Option<String> {
    match val {
        Value::Object(m) => {
            for k in ["path", "Path", "game", "Game"] {
                if let Some(s) = m.get(k).and_then(Value::as_str)
                    && rpcs3_looks_like_path(s)
                {
                    return Some(s.trim().to_owned());
                }
            }
            None
        }
        Value::String(s) if rpcs3_looks_like_path(s) => Some(s.trim().to_owned()),
        _ => None,
    }
}

/// The `PARAM.SFO` of one RPCS3 game folder, or `None`.
///
/// An installed game (`dev_hdd0/game/<ID>`) keeps its manifest at the top of the
/// folder, but an external *Blu-ray folder* dump -- the JB layout RPCS3 also
/// registers in `games.yml` -- keeps it one level down in `PS3_GAME/`:
/// `<dump>/PS3_GAME/PARAM.SFO`. Only probing `<dump>/PARAM.SFO` rejected every
/// one of those dumps with "no PARAM.SFO found".
fn rpcs3_sfo_path(folder: &Path) -> Option<PathBuf> {
    [folder.join("PARAM.SFO"), folder.join("PS3_GAME/PARAM.SFO")]
        .into_iter()
        .find(|candidate| candidate.is_file())
}

/// Append every game folder directly under `root` (a `dev_hdd0/game` or a dump dir).
fn rpcs3_scan_root(root: &Path, errors: &mut Vec<String>) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let Ok(rd) = fs::read_dir(root) else {
        errors.push(format!("{}: {}: not readable", root.display(), "directory"));
        return found;
    };
    let mut entries: Vec<PathBuf> = rd.filter_map(Result::ok).map(|e| e.path()).collect();
    entries.sort();
    for folder in entries {
        if folder.is_dir() && rpcs3_sfo_path(&folder).is_some() {
            found.push(folder);
        }
    }
    found
}

pub fn import_rpcs3_hdd(
    home: Option<&Path>,
    errors: &mut Vec<String>,
    custom: Option<&Path>,
) -> Vec<Value> {
    let home = home
        .map(Path::to_path_buf)
        .or_else(home_dir)
        .unwrap_or_else(|| PathBuf::from("."));
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(raw) = custom {
        // The custom folder the Setup Center prompts for: a dump root, a
        // `dev_hdd0/game` stand-in, or one game folder.
        let expanded = expand_user(raw);
        if expanded.is_dir() && rpcs3_sfo_path(&expanded).is_some() {
            candidates.push(expanded);
        } else if expanded.is_dir() {
            candidates.extend(rpcs3_scan_root(&expanded, errors));
        } else {
            errors.push(format!(
                "{}: not a PlayStation 3 game folder",
                expanded.display()
            ));
        }
    }
    for root in [
        home.join(".config/rpcs3/dev_hdd0/game"),
        home.join(".var/app/net.rpcs3.RPCS3/config/rpcs3/dev_hdd0/game"),
        // rpcs3.net/faq: the macOS build keeps its data (games.yml, dev_hdd0) in
        // ~/Library/Application Support/rpcs3 -- the same folder `detect_dependencies`
        // already knows about for the firmware.
        home.join("Library/Application Support/rpcs3/dev_hdd0/game"),
    ] {
        if !root.is_dir() {
            continue;
        }
        if let Ok(rd) = fs::read_dir(&root) {
            let mut entries: Vec<PathBuf> = rd.filter_map(Result::ok).map(|e| e.path()).collect();
            entries.sort();
            for folder in entries {
                if folder.is_dir() && rpcs3_sfo_path(&folder).is_some() {
                    candidates.push(folder);
                }
            }
        }
    }
    for cfg in [
        home.join(".config/rpcs3"),
        home.join(".var/app/net.rpcs3.RPCS3/config/rpcs3"),
        home.join("Library/Application Support/rpcs3"),
    ] {
        for fname in ["games.yml", "config.yml"] {
            let path = cfg.join(fname);
            if !path.is_file() {
                continue;
            }
            let Ok(text) = fs::read_to_string(&path) else {
                continue;
            };
            let Ok(map) = parse_yaml_def(&text) else {
                continue;
            };
            if fname == "games.yml" {
                for (k, v) in &map {
                    if rpcs3_looks_like_path(k) {
                        candidates.push(PathBuf::from(k.trim()));
                    }
                    if let Some(p) = rpcs3_path_value(v) {
                        candidates.push(PathBuf::from(p));
                    }
                }
            } else if let Some(games_val) = map.get("games") {
                match games_val {
                    Value::Object(m) => {
                        for (k, v) in m {
                            if let Some(p) = rpcs3_path_value(v) {
                                candidates.push(PathBuf::from(p));
                            } else if rpcs3_looks_like_path(k) {
                                candidates.push(PathBuf::from(k.trim()));
                            }
                        }
                    }
                    Value::Array(arr) => {
                        for v in arr {
                            if let Some(p) = rpcs3_path_value(v) {
                                candidates.push(PathBuf::from(p));
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let mut games = Vec::new();
    let mut seen = HashSet::new();
    for cand in candidates {
        let expanded = expand_user(&cand);
        if !expanded.exists() {
            errors.push(format!("{}: not found", expanded.display()));
            continue;
        }
        let name = if expanded.is_dir() {
            let Some(sfo) = rpcs3_sfo_path(&expanded) else {
                errors.push(format!("{}: no PARAM.SFO found", expanded.display()));
                continue;
            };
            // The fallback is the game folder, never the manifest's own parent:
            // an installed game keeps `PARAM.SFO` at the top of its folder, but a
            // JB Blu-ray dump keeps it in `PS3_GAME/`.
            read_sfo_title(
                &sfo,
                expanded.file_name().and_then(|n| n.to_str()).unwrap_or(""),
            )
        } else if expanded.is_file()
            && expanded
                .extension()
                .and_then(|e| e.to_str())
                .is_some_and(|e| e.eq_ignore_ascii_case("iso"))
        {
            expanded
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_owned()
        } else {
            errors.push(format!(
                "{}: not a PlayStation 3 game folder or ISO",
                expanded.display()
            ));
            continue;
        };
        let real = fs::canonicalize(&expanded).unwrap_or_else(|_| expanded.clone());
        if !seen.insert(real) {
            continue;
        }
        let pstr = expanded.to_string_lossy().into_owned();
        games.push(json!({
            "name": name,
            "platform": "PlayStation 3",
            "genre": "",
            "path": pstr,
            // A PS3 folder under `~/PS3 Games/` has a space in it; the unquoted form
            // split the path into several arguments and never launched.
            "launch": join_command(&["rpcs3".to_owned(), pstr.clone()]),
            "source": "rpcs3",
            "added_at": now,
        }));
    }
    games
}

pub fn import_vita3k(home: Option<&Path>, custom: Option<&Path>) -> Vec<Value> {
    let home = home
        .map(Path::to_path_buf)
        .or_else(home_dir)
        .unwrap_or_else(|| PathBuf::from("."));
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Some(raw) = custom {
        roots.push(expand_user(raw));
    }
    roots.extend([
        home.join(".local/share/Vita3K/Vita3K/ux0/app"),
        home.join(".config/Vita3K/ux0/app"),
        home.join(".var/app/org.vita3k.Vita3K/data/Vita3K/Vita3K/ux0/app"),
    ]);
    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let mut games = Vec::new();
    for root in roots {
        if !root.is_dir() {
            continue;
        }
        if let Ok(rd) = fs::read_dir(&root) {
            let mut entries: Vec<PathBuf> = rd.filter_map(Result::ok).map(|e| e.path()).collect();
            entries.sort();
            for folder in entries {
                if !folder.is_dir() {
                    continue;
                }
                let sfo = folder.join("sce_sys/param.sfo");
                let fname = folder.file_name().and_then(|n| n.to_str()).unwrap_or("");
                // Vita3K's manifest lives at `<game>/sce_sys/param.sfo`, so the
                // title has to fall back to the game folder, never to "sce_sys".
                let sfo_title = if sfo.is_file() {
                    read_sfo_title(&sfo, fname)
                } else {
                    fname.to_owned()
                };
                let title = resolve_vita_title(&sfo_title, fname, &sfo_title);
                games.push(json!({
                    "name": title,
                    "platform": "PlayStation Vita",
                    "genre": "",
                    "path": folder.to_string_lossy(),
                    "source": "vita3k",
                    "added_at": now,
                }));
            }
        }
        if !games.is_empty() {
            break;
        }
    }
    games
}

pub fn detect_dependencies(emulator_name: &str, home: Option<&Path>) -> Value {
    let home = home
        .map(Path::to_path_buf)
        .or_else(home_dir)
        .unwrap_or_else(|| PathBuf::from("."));
    let hints: Vec<(&str, PathBuf)> = if IS_MACOS {
        let lib = home.join("Library/Application Support");
        match emulator_name {
            "DuckStation" => vec![("PSX BIOS (scph1001.bin)", lib.join("DuckStation/bios"))],
            "RPCS3" => vec![("PS3 firmware (dev_flash)", lib.join("rpcs3/dev_flash"))],
            "RetroArch" => vec![(
                "System/BIOS directory",
                home.join("Documents/RetroArch/system"),
            )],
            _ => Vec::new(),
        }
    } else {
        match emulator_name {
            "DuckStation" => vec![
                (
                    "PSX BIOS (scph1001.bin)",
                    home.join(".local/share/duckstation/bios"),
                ),
                (
                    "PSX BIOS (scph1001.bin)",
                    home.join(".var/app/org.duckstation.DuckStation/data/duckstation/bios"),
                ),
            ],
            "PCSX2" => vec![
                ("PS2 BIOS folder", home.join(".config/PCSX2/bios")),
                (
                    "PS2 BIOS folder",
                    home.join(".var/app/net.pcsx2.PCSX2/config/PCSX2/bios"),
                ),
            ],
            "RPCS3" => vec![
                (
                    "PS3 firmware (dev_flash)",
                    home.join(".config/rpcs3/dev_flash"),
                ),
                (
                    "PS3 firmware (dev_flash)",
                    home.join(".var/app/net.rpcs3.RPCS3/config/rpcs3/dev_flash"),
                ),
            ],
            "RetroArch" => vec![
                (
                    "System/BIOS directory",
                    home.join(".config/retroarch/system"),
                ),
                (
                    "System/BIOS directory",
                    home.join(".var/app/org.libretro.RetroArch/config/retroarch/system"),
                ),
            ],
            _ => Vec::new(),
        }
    };
    let mut required = Vec::new();
    let mut missing = Vec::new();
    for (label, path) in hints {
        let found = path.is_file()
            || (path.is_dir()
                && fs::read_dir(&path)
                    .ok()
                    .and_then(|mut rd| rd.next())
                    .is_some());
        let entry = json!({
            "name": label,
            "path": path.to_string_lossy(),
            "found": found,
        });
        if !found {
            missing.push(entry.clone());
        }
        required.push(entry);
    }
    json!({"required": required, "missing": missing})
}

pub fn discover_profiles(root_dir: &Path, data_dir: &Path) -> BTreeMap<String, String> {
    let adapters = load_adapters(root_dir, Some(data_dir));
    let mut profiles: BTreeMap<String, String> = BTreeMap::new();
    for adapter in &adapters {
        if profiles.contains_key(&adapter.platform) {
            continue;
        }
        let prefix = detect_adapter_prefix(adapter);
        if prefix.is_empty() {
            continue;
        }
        let dummy = json!({"name": adapter.label});
        if let Ok(argv) = build_adapter_argv(adapter, &dummy, "{path}", Some(prefix), "") {
            profiles.insert(adapter.platform.clone(), join_command(&argv));
        }
    }
    if which("dosbox").is_some() {
        profiles
            .entry("DOSBox".to_owned())
            .or_insert_with(|| "dosbox {path}".to_owned());
    }
    if !IS_WINDOWS && which("wine").is_some() {
        profiles
            .entry("Windows".to_owned())
            .or_insert_with(|| "wine {path}".to_owned());
    }
    profiles
}

#[cfg(test)]
mod tests {
    use super::*;

    /// PP-240: a 10+ disc set keeps its disc order in the generated playlist.
    #[test]
    fn multi_disc_groups_sort_discs_naturally() {
        let dir = Path::new("/roms");
        let paths = vec![
            dir.join("Game (Disc 10).cue"),
            dir.join("Game (Disc 2).cue"),
            dir.join("Game (Disc 1).cue"),
        ];
        let groups = group_multi_disc(&paths);
        let names: Vec<String> = groups[0]
            .iter()
            .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            names,
            vec![
                "Game (Disc 1).cue".to_owned(),
                "Game (Disc 2).cue".to_owned(),
                "Game (Disc 10).cue".to_owned(),
            ]
        );
    }

    /// RH-192: a symlinked ROM subdirectory is walked (loop-safely) instead of skipped.
    #[cfg(unix)]
    #[test]
    fn scan_directory_follows_symlinked_subdirectories() {
        use std::os::unix::fs::symlink;
        let dir = tempfile::tempdir().expect("temp dir");
        let roms = dir.path().join("roms");
        fs::create_dir_all(&roms).expect("roms");
        let shared = dir.path().join("shared/snes");
        fs::create_dir_all(&shared).expect("shared");
        fs::write(shared.join("game.sfc"), b"rom").expect("rom file");
        fs::write(roms.join("top.sfc"), b"rom").expect("top rom");
        symlink(dir.path().join("shared/snes"), roms.join("snes")).expect("symlink");
        // A self-referential link must not loop.
        symlink(&roms, roms.join("loop")).expect("loop symlink");

        let ext: HashSet<String> = ["sfc".to_owned()].into_iter().collect();
        let found = scan_directory(&roms, &ext, true).expect("scan");
        let names: Vec<String> = found
            .iter()
            .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        assert!(names.contains(&"game.sfc".to_owned()), "{names:?}");
        assert!(names.contains(&"top.sfc".to_owned()), "{names:?}");
        assert_eq!(names.len(), 2, "{names:?}");
    }

    /// RH-192: a playlist we generated because the ROM folder is read-only is reused,
    /// so a re-import keeps the same row path instead of falling back to Disc 1.
    #[test]
    fn an_existing_generated_playlist_for_the_same_discs_is_reused() {
        let dir = tempfile::tempdir().expect("temp dir");
        let data_dir = dir.path().join("data");
        let roms = dir.path().join("roms");
        fs::create_dir_all(&roms).expect("roms");
        let discs = vec![
            roms.join("Game (Disc 1).chd"),
            roms.join("Game (Disc 2).chd"),
        ];
        for disc in &discs {
            fs::write(disc, b"disc").expect("disc");
        }

        // A plain file where the playlist directory should be: the ROM folder rejects
        // the write exactly like a read-only mount does, so the generated copy wins.
        let blocked = dir.path().join("blocked");
        fs::write(&blocked, b"not a directory").expect("blocker");
        let unwritable = blocked.join("nested");

        let first =
            write_m3u_playlist(&discs, "game", Some(&unwritable), &data_dir).expect("first write");
        assert_eq!(first, data_dir.join("generated/game.m3u"));
        let second =
            write_m3u_playlist(&discs, "game", Some(&unwritable), &data_dir).expect("reuse");
        assert_eq!(second, first);

        // A playlist that names different discs is never handed back as ours.
        let other = vec![roms.join("Other (Disc 1).chd")];
        for disc in &other {
            fs::write(disc, b"disc").expect("disc");
        }
        assert_eq!(
            write_m3u_playlist(&other, "game", Some(&unwritable), &data_dir),
            None
        );
    }

    /// A minimal `PARAM.SFO` (format `\x00PSF`, UTF-8 keys and values).
    fn sfo_bytes(entries: &[(&str, &str)]) -> Vec<u8> {
        let mut keys = Vec::new();
        let mut key_offsets = Vec::new();
        for (k, _) in entries {
            key_offsets.push(keys.len() as u16);
            keys.extend_from_slice(k.as_bytes());
            keys.push(0);
        }
        let mut data = Vec::new();
        let mut data_offsets = Vec::new();
        let mut data_lens = Vec::new();
        for (_, v) in entries {
            data_offsets.push(data.len() as u32);
            let raw = v.as_bytes();
            data_lens.push(raw.len() as u32);
            data.extend_from_slice(raw);
            data.push(0);
        }
        while data.len() % 4 != 0 {
            data.push(0);
        }
        let index_len = 20 + entries.len() * 16;
        let key_table_start = index_len as u32;
        let data_table_start = key_table_start + keys.len() as u32;
        let mut out = Vec::new();
        out.extend_from_slice(b"\x00PSF");
        out.extend_from_slice(&0x0000_0101_u32.to_le_bytes());
        out.extend_from_slice(&key_table_start.to_le_bytes());
        out.extend_from_slice(&data_table_start.to_le_bytes());
        out.extend_from_slice(&(entries.len() as u32).to_le_bytes());
        for i in 0..entries.len() {
            out.extend_from_slice(&key_offsets[i].to_le_bytes());
            // 0x0204 is what real PS3/Vita SFOs use for UTF-8 string values.
            out.extend_from_slice(&0x0204_u16.to_le_bytes());
            out.extend_from_slice(&data_lens[i].to_le_bytes());
            out.extend_from_slice(&(data_lens[i] + 1).to_le_bytes());
            out.extend_from_slice(&data_offsets[i].to_le_bytes());
        }
        out.extend_from_slice(&keys);
        out.extend_from_slice(&data);
        out
    }

    #[test]
    fn an_external_jb_dump_is_found_through_its_ps3_game_folder() {
        // PP-151: a Blu-ray folder dump keeps `PARAM.SFO` one level down, in
        // `PS3_GAME/`. Only probing `<dump>/PARAM.SFO` rejected every dump.
        let dir = tempfile::tempdir().expect("temp dir");
        let dump = dir.path().join("My Blu-ray Game");
        let ps3_game = dump.join("PS3_GAME");
        fs::create_dir_all(&ps3_game).expect("dirs");
        fs::write(
            ps3_game.join("PARAM.SFO"),
            sfo_bytes(&[("TITLE", "Blu-ray Title")]),
        )
        .expect("sfo");
        fs::write(dump.join("PS3_DISC.SFB"), b"x").expect("disc id");
        let config = dir.path().join(".config/rpcs3");
        fs::create_dir_all(&config).expect("config dir");
        fs::write(
            config.join("games.yml"),
            format!("{}:\n  title: Blu-ray\n", dump.display()),
        )
        .expect("games.yml");

        let mut errors = Vec::new();
        let games = import_rpcs3_hdd(Some(dir.path()), &mut errors, None);
        assert_eq!(games.len(), 1, "errors: {errors:?}");
        assert_eq!(games[0]["name"], "Blu-ray Title");
        assert_eq!(Path::new(games[0]["path"].as_str().unwrap()), dump);
    }

    #[test]
    fn a_config_yml_list_item_is_read_as_a_mapping() {
        // PP-151: without PyYAML the fallback parser turned `- path: X` into the
        // string "path: X" and every consumer dropped the entry.
        let parsed = parse_yaml_def("games:\n  - path: /games/ps3\n").expect("yaml");
        assert_eq!(parsed["games"], json!([{"path": "/games/ps3"}]));
    }

    #[test]
    fn a_vita_manifest_without_title_falls_back_to_the_game_folder() {
        // RH-147: the fallback used to be `param_sfo.parent()`, which is literally
        // "sce_sys" for `<game>/sce_sys/param.sfo`, so games were named "sce_sys".
        let dir = tempfile::tempdir().expect("temp dir");
        let game = dir.path().join("PCSE00001");
        let sce_sys = game.join("sce_sys");
        fs::create_dir_all(&sce_sys).expect("dirs");
        let sfo = sce_sys.join("param.sfo");
        fs::write(&sfo, sfo_bytes(&[("APP_VER", "01.00")])).expect("sfo");

        assert_eq!(read_sfo_title(&sfo, "PCSE00001"), "PCSE00001");
        assert_eq!(
            read_sfo_title(&sce_sys.join("missing.sfo"), "PCSE00001"),
            "PCSE00001"
        );

        // `STITLE` alone is enough (Vita manifests often carry only the short title).
        fs::write(&sfo, sfo_bytes(&[("STITLE", "Uncharted")])).expect("sfo");
        assert_eq!(read_sfo_title(&sfo, "PCSE00001"), "Uncharted");

        // `TITLE` still wins when both are present.
        fs::write(
            &sfo,
            sfo_bytes(&[("STITLE", "Short"), ("TITLE", "Uncharted: Golden Abyss")]),
        )
        .expect("sfo");
        assert_eq!(read_sfo_title(&sfo, "PCSE00001"), "Uncharted: Golden Abyss");
    }

    #[test]
    fn imported_launch_commands_are_quoted() {
        // RH-146: `format!("rpcs3 {path}")` split a path with spaces into several args.
        let home = tempfile::tempdir().expect("home");
        let hdd = home.path().join(".config/rpcs3/dev_hdd0/game");
        // A real install directory can contain a space; that is what used to break.
        let game = hdd.join("Demon's Souls BLES00001");
        std::fs::create_dir_all(&game).expect("game dir");
        std::fs::write(
            game.join("PARAM.SFO"),
            sfo_bytes(&[("TITLE", "Demon's Souls")]),
        )
        .expect("sfo");
        let mut errors = Vec::new();
        let games = import_rpcs3_hdd(Some(home.path()), &mut errors, None);
        let entry = games.first().expect("one imported game");
        assert_eq!(entry["name"], json!("Demon's Souls"));
        let launch = entry["launch"].as_str().unwrap_or("");
        assert!(launch.starts_with("rpcs3 "), "{launch}");
        assert!(launch.contains('\''), "the path must be quoted: {launch}");
        assert_eq!(
            openbox_platform::split_command(launch)
                .expect("round trip")
                .len(),
            2,
            "a quoted path is one argument: {launch}"
        );
    }

    #[test]
    fn a_scummvm_section_with_spaces_stays_one_argument() {
        // RH-146: `scummvm <section>` split on the space in an INI section name.
        let home = tempfile::tempdir().expect("home");
        let cfg = home.path().join(".config/scummvm");
        std::fs::create_dir_all(&cfg).expect("dirs");
        std::fs::write(
            cfg.join("scummvm.ini"),
            "[scummvm]\nversion=2\n[monkey island]\ndescription=The Secret of Monkey Island\npath=/games/mi\n",
        )
        .expect("ini");

        let games = import_scummvm(Some(home.path()), None);
        let entry = games.first().expect("one imported game");
        assert_eq!(entry["scummvm_id"], json!("monkey island"));
        let launch = entry["launch"].as_str().unwrap_or("");
        let argv = openbox_platform::split_command(launch).expect("round trip");
        assert_eq!(argv[0], "scummvm");
        assert_eq!(
            argv.last().map(String::as_str),
            Some("monkey island"),
            "{launch}"
        );
    }

    fn bundled_adapters() -> Vec<Adapter> {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        load_adapters(&root, None)
    }

    #[test]
    fn scan_keeps_compound_extensions_and_drops_plain_png() {
        // pico8-pico8.yaml declares "p8.png": the cartridge is <name>.p8.png,
        // and a plain "png" in a ROM tree is cover art, not a game.
        let adapters = bundled_adapters();
        let dir = tempfile::tempdir().expect("temp dir");
        let root = dir.path();
        fs::write(root.join("game.p8.png"), b"cart").expect("cart");
        fs::write(root.join("celeste.p8"), b"cart").expect("cart");
        fs::write(root.join("boxart.png"), b"png").expect("cover");
        fs::create_dir_all(root.join("media")).expect("dir");
        fs::write(root.join("media/screenshot.png"), b"png").expect("shot");

        let found = scan_directory(root, &extensions_set(&adapters), true).expect("scan");
        let mut names: Vec<String> = found
            .iter()
            .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        names.sort();
        assert_eq!(names, vec!["celeste.p8", "game.p8.png"]);

        let additions =
            import_multi_platform(&root.to_string_lossy(), &adapters, false, None, root, true)
                .expect("import");
        let mut imported: Vec<(String, String)> = additions
            .iter()
            .map(|row| {
                (
                    row["name"].as_str().unwrap_or_default().to_owned(),
                    row["platform"].as_str().unwrap_or_default().to_owned(),
                )
            })
            .collect();
        imported.sort();
        assert_eq!(
            imported,
            vec![
                ("celeste".to_owned(), "PICO-8".to_owned()),
                ("game".to_owned(), "PICO-8".to_owned()),
            ]
        );
    }

    #[test]
    fn import_detects_psp_iso_archives_and_reports_progress() {
        use std::io::Write;
        use std::sync::Mutex;
        let adapters = bundled_adapters();
        let dir = tempfile::tempdir().unwrap();
        let psp_dir = dir.path().join("PlayStation").join("PSP");
        fs::create_dir_all(&psp_dir).unwrap();
        let psp_iso = psp_dir.join("game.iso");
        fs::write(&psp_iso, vec![0u8; 4096]).unwrap();

        let zip_path = dir.path().join("Minish.zip");
        {
            let file = fs::File::create(&zip_path).unwrap();
            let mut zip = zip::ZipWriter::new(file);
            let opts: zip::write::SimpleFileOptions = zip::write::SimpleFileOptions::default();
            zip.start_file("readme.txt", opts).unwrap();
            zip.write_all(b"hi").unwrap();
            zip.start_file("Minish Cap.gba", opts).unwrap();
            zip.write_all(b"rom").unwrap();
            zip.finish().unwrap();
        }

        let events = Mutex::new(Vec::new());
        let cb = |ev: FolderImportProgress| events.lock().unwrap().push(ev);
        let items = import_multi_platform_with_options(
            &dir.path().to_string_lossy(),
            &adapters,
            false,
            None,
            dir.path(),
            true,
            true,
            Some(&cb),
        )
        .unwrap();
        let iso = items
            .iter()
            .find(|v| v["name"].as_str() == Some("game"))
            .unwrap();
        assert_eq!(iso["platform"], json!("PSP"));
        let gba = items
            .iter()
            .find(|v| v["name"].as_str() == Some("Minish"))
            .unwrap();
        assert_eq!(gba["platform"], json!("Game Boy Advance"));
        assert_eq!(gba["archive_member"], json!("Minish Cap.gba"));
        assert_eq!(gba["extract_archive"], json!(true));
        let recorded = events.lock().unwrap();
        assert!(recorded.iter().any(|e| e.phase == "scanning"));
        assert!(
            recorded
                .iter()
                .any(|e| e.phase == "detecting" && e.total == 2)
        );
    }
}
