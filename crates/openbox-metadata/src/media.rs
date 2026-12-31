//! Media hygiene, region priority, duplicate detection, cache cleanup, durable media queue,
//! and Steam/GOG/Bezel/Screenshot/Media-Pack helpers (`pkg/parity/parity_media.py`,
//! `parity_premium.py`, `parity_integrations.py`, `pkg/state/media_probe.py`).

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use openbox_io::{ArchiveLimits, atomic_write_text, safe_zip_extract};
use openbox_platform::{expand_user, file_lock, safe_identifier, which};
use openbox_runtime::AppState;
use openbox_runtime::media_probe::{MEDIA_PATH_FIELDS, MEDIA_TYPES_ALL};
use parking_lot::Mutex;
use regex::Regex;
use serde_json::{Map, Value, json};
use sha1::{Digest as _, Sha1};
use sha2::Sha256;

use crate::emumovies::{download_emumovies_media, load_emumovies_credentials};
use crate::http::{
    HttpRequestOpts, download_bytes_sync, download_file_sync, ext_from_url, http_get_json,
    quote_path,
};
use crate::lbdb::apply_game_metadata;
use crate::providers::{download_candidate_media, search_all};
use crate::steamgrid;

pub const REGION_PRIORITY_DEFAULT: &[&str] = &["North America", "World", "Europe", "Japan", ""];
pub const VIDEO_FIELDS: &[&str] = &[
    "video_snap",
    "video_theme",
    "video_trailer",
    "video_recording",
];

pub const MEDIA_QUEUE_MAX: usize = 5000;
pub const MEDIA_QUEUE_MAX_ATTEMPTS: usize = 3;
pub const MEDIA_QUEUE_BACKOFF_SECS: &[u64] = &[5, 30, 120];
const BUILTIN_QUEUE_SOURCES: &[&str] = &[
    "launchbox",
    "screenscraper",
    "igdb",
    "steamgriddb",
    "emumovies",
];

static HTML_TAG_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"<[^>]+>").unwrap());

pub fn sort_images_by_region(images: &[Value], region_priority: &[String]) -> Vec<Value> {
    let mut sorted = images.to_vec();
    sorted.sort_by(|a, b| {
        let ra = a.get("region").and_then(Value::as_str).unwrap_or("");
        let rb = b.get("region").and_then(Value::as_str).unwrap_or("");
        let ia = region_priority
            .iter()
            .position(|p| p == ra)
            .unwrap_or(region_priority.len());
        let ib = region_priority
            .iter()
            .position(|p| p == rb)
            .unwrap_or(region_priority.len());
        let fa = a.get("filename").and_then(Value::as_str).unwrap_or("");
        let fb = b.get("filename").and_then(Value::as_str).unwrap_or("");
        (ia, fa).cmp(&(ib, fb))
    });
    sorted
}

fn fingerprint_file(path: &Path) -> Result<String, std::io::Error> {
    let size = fs::metadata(path)?.len();
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(format!("{size}:{}", hex::encode(hasher.finalize())))
}

fn canonical_path_loose(p: &Path) -> PathBuf {
    fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf())
}

/// Stable identity for a file: device/inode on Unix, volume/file index on
/// Windows (so hardlink aliases collapse there too), canonical path as the
/// fallback when the platform does not report an index.
fn file_identity(path: &Path) -> Option<String> {
    let meta = fs::metadata(path).ok()?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Some(format!("{}:{}", meta.dev(), meta.ino()))
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        match (meta.volume_serial_number(), meta.file_index()) {
            (Some(volume), Some(index)) => Some(format!("{volume}:{index}")),
            _ => Some(canonical_path_loose(path).to_string_lossy().into_owned()),
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = meta;
        Some(canonical_path_loose(path).to_string_lossy().into_owned())
    }
}

fn inside_roots(path: &Path, roots: &[PathBuf]) -> bool {
    let resolved = canonical_path_loose(path);
    roots
        .iter()
        .any(|root| resolved == *root || resolved.starts_with(root))
}

pub fn find_duplicate_media(games: &[Value], allowed_roots: &[PathBuf]) -> Vec<Value> {
    // One entry per physical file: aliases (spellings, links, hardlinks) collapse to
    // the same identity, so they can never become a keep/duplicate pair that cleanup
    // would then unlink (RH-96).
    let mut size_buckets: HashMap<u64, HashMap<String, PathBuf>> = HashMap::new();
    for game in games {
        let mut paths: Vec<String> = Vec::new();
        for field in MEDIA_PATH_FIELDS {
            if let Some(s) = game
                .get(*field)
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                paths.push(s.to_owned());
            }
        }
        if let Some(shots) = game.get("screenshots").and_then(Value::as_array) {
            for shot in shots {
                if let Some(s) = shot.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    paths.push(s.to_owned());
                }
            }
        }
        for raw in paths {
            let p = expand_user(Path::new(&raw));
            let Ok(meta) = fs::symlink_metadata(&p) else {
                continue;
            };
            if meta.file_type().is_symlink() || !meta.is_file() {
                continue;
            }
            let Ok(resolved) = fs::canonicalize(&p) else {
                continue;
            };
            let Some(identity) = file_identity(&resolved) else {
                continue;
            };
            size_buckets
                .entry(meta.len())
                .or_default()
                .entry(identity)
                .or_insert(resolved);
        }
    }

    let roots: Vec<PathBuf> = allowed_roots
        .iter()
        .map(|r| canonical_path_loose(&expand_user(r)))
        .collect();
    let mut groups = Vec::new();
    for files in size_buckets.into_values() {
        if files.len() <= 1 {
            continue;
        }
        let mut buckets: HashMap<String, Vec<PathBuf>> = HashMap::new();
        for (_, path) in files {
            if let Ok(key) = fingerprint_file(&path) {
                buckets.entry(key).or_default().push(path);
            }
        }
        for mut paths in buckets.into_values() {
            if paths.len() <= 1 {
                continue;
            }
            paths.sort();
            paths.dedup();
            let keep = paths
                .iter()
                .find(|candidate| inside_roots(candidate, &roots))
                .cloned()
                .unwrap_or_else(|| paths[0].clone());
            let duplicates: Vec<Value> = paths
                .into_iter()
                .filter(|p| *p != keep)
                .map(|p| Value::String(p.to_string_lossy().into_owned()))
                .collect();
            if duplicates.is_empty() {
                continue;
            }
            groups.push(json!({"keep": keep.to_string_lossy(), "duplicates": duplicates}));
        }
    }
    groups
}

pub fn cleanup_generated_cache(data_root: &Path, days: u64) -> Value {
    let root = expand_user(data_root).join("cache").join("media");
    let mut deleted = 0usize;
    let mut bytes = 0u64;
    let mut skipped = 0usize;
    let is_ok_dir = fs::symlink_metadata(&root)
        .map(|m| m.is_dir() && !m.file_type().is_symlink())
        .unwrap_or(false);
    if !is_ok_dir {
        return json!({
            "root": root.to_string_lossy(),
            "deleted": 0,
            "bytes": 0,
            "skipped": 0,
        });
    }
    let now_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let cutoff = now_secs.saturating_sub(days.saturating_mul(86400));
    let mut files = Vec::new();
    collect_non_symlink_files(&root, &mut files);
    files.sort();
    for path in files {
        let Ok(meta) = fs::metadata(&path) else {
            continue;
        };
        let mtime = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs())
            .unwrap_or(now_secs);
        if mtime >= cutoff {
            continue;
        }
        match fs::remove_file(&path) {
            Ok(()) => {
                deleted += 1;
                bytes = bytes.saturating_add(meta.len());
            }
            Err(_) => {
                skipped += 1;
            }
        }
    }
    json!({
        "root": root.to_string_lossy(),
        "deleted": deleted,
        "bytes": bytes,
        "skipped": skipped,
    })
}

fn collect_non_symlink_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    for entry in rd.flatten() {
        let p = entry.path();
        let Ok(meta) = fs::symlink_metadata(&p) else {
            continue;
        };
        if meta.file_type().is_symlink() {
            continue;
        }
        if meta.is_dir() {
            collect_non_symlink_files(&p, out);
        } else if meta.is_file() {
            out.push(p);
        }
    }
}

pub fn cleanup_duplicates(
    duplicate_groups: &[Value],
    dry_run: bool,
    allowed_roots: &[PathBuf],
) -> Vec<String> {
    let roots: Vec<PathBuf> = allowed_roots
        .iter()
        .map(|r| canonical_path_loose(&expand_user(r)))
        .collect();
    if roots.is_empty() && !dry_run {
        return Vec::new();
    }
    let mut deleted = Vec::new();
    for group in duplicate_groups {
        let keep_identity = group
            .get("keep")
            .and_then(Value::as_str)
            .map(Path::new)
            .and_then(|keep| fs::canonicalize(expand_user(keep)).ok())
            .and_then(|resolved| file_identity(&resolved));
        let Some(dups) = group.get("duplicates").and_then(Value::as_array) else {
            continue;
        };
        for pval in dups {
            let Some(ps) = pval.as_str() else {
                continue;
            };
            let target = expand_user(Path::new(ps));
            let Ok(meta) = fs::symlink_metadata(&target) else {
                continue;
            };
            if meta.file_type().is_symlink() || !meta.is_file() {
                continue;
            }
            let Ok(resolved) = fs::canonicalize(&target) else {
                continue;
            };
            if let (Some(keep), Some(identity)) = (&keep_identity, file_identity(&resolved))
                && *keep == identity
            {
                // Same physical file as the keep entry: unlinking it would destroy it.
                continue;
            }
            if !roots.is_empty() && !inside_roots(&resolved, &roots) {
                continue;
            }
            let display = resolved.to_string_lossy().into_owned();
            if dry_run {
                deleted.push(display);
                continue;
            }
            if fs::remove_file(&resolved).is_ok() {
                deleted.push(display);
            }
        }
    }
    deleted
}

pub fn active_video(
    app: &AppState,
    game: &Value,
    priorities: Option<&[String]>,
) -> Option<(String, String)> {
    let default_pri: Vec<String> = VIDEO_FIELDS.iter().map(|s| (*s).to_owned()).collect();
    let pri = priorities.unwrap_or(&default_pri);
    for field in pri {
        let raw = game.get(field).and_then(Value::as_str).unwrap_or("").trim();
        if !raw.is_empty() && Path::new(raw).is_file() {
            let san = app.media_probe.sanitize_media_path(raw);
            if !san.is_empty() {
                return Some((field.clone(), raw.to_owned()));
            }
        }
    }
    let legacy = game
        .get("video")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !legacy.is_empty() && Path::new(legacy).is_file() {
        let san = app.media_probe.sanitize_media_path(legacy);
        if !san.is_empty() {
            return Some(("video".to_owned(), legacy.to_owned()));
        }
    }
    None
}

// ── Durable media download queue ───────────────────────────────────────────

fn media_item_id(
    game_id: &str,
    source: &str,
    kind: &str,
    variant: &str,
    overwrite: bool,
) -> String {
    // `overwrite` is part of the identity: `append_media_item` keeps a
    // non-overwrite and an overwrite job side by side, which produced two
    // entries carrying the same id (PP-260). The suffix is only added for
    // overwrite jobs so existing non-overwrite queue ids stay stable.
    let mut seed = format!("{game_id}|{source}|{kind}");
    if !variant.is_empty() {
        seed.push('|');
        seed.push_str(variant);
    }
    if overwrite {
        seed.push_str("|overwrite");
    }
    let mut h = Sha1::new();
    h.update(seed.as_bytes());
    let hex_s = hex::encode(h.finalize());
    format!("mq-{}", &hex_s[..12])
}

fn clean_media_source(source: &str, data: &Map<String, Value>) -> Result<String, String> {
    let mut val = source.trim().to_owned();
    if val.is_empty() {
        let s = data
            .get("source")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if BUILTIN_QUEUE_SOURCES.contains(&s) {
            val = s.to_owned();
        } else if data
            .get("launchbox_db_id")
            .is_some_and(|v| !v.is_null() && v.as_str() != Some(""))
        {
            val = "launchbox".to_owned();
        } else if data
            .get("emumovies")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            val = "emumovies".to_owned();
        } else if data
            .get("steamgrid_id")
            .or_else(|| data.get("steamgriddb_id"))
            .is_some_and(|v| !v.is_null() && v.as_str() != Some(""))
        {
            val = "steamgriddb".to_owned();
        } else {
            val = "launchbox".to_owned();
        }
    }
    let plugin_id = val.strip_prefix("plugin:").unwrap_or("");
    if BUILTIN_QUEUE_SOURCES.contains(&val.as_str())
        || (!plugin_id.is_empty() && safe_identifier(plugin_id, "plugin_id").is_ok())
    {
        Ok(val)
    } else {
        // `plugin:../../x` used to be accepted and split into a plugin id at
        // download time, naming a directory outside the plugins root (PP-260).
        Err(format!("Unsupported media source: {val}"))
    }
}

fn valid_media_kind(kind: &str) -> Result<String, String> {
    let val = kind.trim();
    if val.is_empty() {
        return Err("A media kind is required.".to_owned());
    }
    if !MEDIA_TYPES_ALL.contains(&val) && val != "video_recording" {
        return Err(format!("Unsupported media kind: {val}"));
    }
    Ok(val.to_owned())
}

pub fn normalize_media_queue_item(raw: &Value) -> Result<Value, String> {
    let obj = raw
        .as_object()
        .ok_or_else(|| "Media queue jobs must be objects.".to_owned())?;
    let mut data = obj.clone();
    let game_id = data
        .get("game_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    let kinds: Vec<String> = data
        .get("media")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_owned())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let mut kind = data
        .get("kind")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    if kind.is_empty() {
        kind = kinds.first().cloned().unwrap_or_else(|| "cover".to_owned());
    }
    let source = clean_media_source(
        data.get("source").and_then(Value::as_str).unwrap_or(""),
        &data,
    )?;
    if !kinds.is_empty() {
        data.insert(
            "media".into(),
            Value::Array(kinds.into_iter().map(Value::String).collect()),
        );
    }
    let attempts = data
        .get("attempts")
        .and_then(Value::as_u64)
        .unwrap_or(0)
        .min(MEDIA_QUEUE_MAX_ATTEMPTS as u64);
    let state_s = match data.get("state").and_then(Value::as_str).unwrap_or("") {
        "failed" => "failed",
        _ => "queued",
    };
    let last_error: String = data
        .get("last_error")
        .and_then(Value::as_str)
        .unwrap_or("")
        .chars()
        .take(500)
        .collect();
    let next_attempt_at = data
        .get("next_attempt_at")
        .and_then(Value::as_f64)
        .unwrap_or(0.0)
        .max(0.0);
    // `variant` keeps several URLs of one kind apart (the plugin provider's
    // screenshots): without it the `(game_id, source, kind)` dedupe key replaced
    // the previous entry and only the last screenshot survived (PP-182).
    let variant: String = data
        .get("variant")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .chars()
        .take(64)
        .collect();
    let overwrite_flag = data
        .get("overwrite")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let id = data
        .get("id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| media_item_id(&game_id, &source, &kind, &variant, overwrite_flag));
    if !variant.is_empty() {
        data.insert("variant".into(), Value::String(variant.clone()));
    }

    data.insert("game_id".into(), Value::String(game_id));
    data.insert("source".into(), Value::String(source));
    data.insert("kind".into(), Value::String(kind));
    data.insert(
        "url".into(),
        Value::String(
            data.get("url")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        ),
    );
    data.insert(
        "overwrite".into(),
        Value::Bool(
            data.get("overwrite")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        ),
    );
    data.insert("attempts".into(), json!(attempts));
    data.insert("state".into(), Value::String(state_s.to_owned()));
    data.insert("last_error".into(), Value::String(last_error));
    data.insert("next_attempt_at".into(), json!(next_attempt_at));
    data.insert("id".into(), Value::String(id));
    Ok(Value::Object(data))
}

pub fn load_normalized_media_queue(queue_path: &Path) -> Vec<Value> {
    let Ok(raw) = fs::read_to_string(queue_path) else {
        return Vec::new();
    };
    let Ok(Value::Array(arr)) = serde_json::from_str::<Value>(&raw) else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|it| normalize_media_queue_item(it).ok())
        .collect()
}

pub fn save_media_queue(queue_path: &Path, items: &[Value]) -> Result<(), String> {
    let text = serde_json::to_string_pretty(items).map_err(|e| e.to_string())?;
    atomic_write_text(queue_path, &text, 0o600).map_err(|e| e.to_string())?;
    Ok(())
}

fn with_queue_lock<T, F: FnOnce() -> T>(queue_path: &Path, f: F) -> T {
    let parent = queue_path.parent().unwrap_or_else(|| Path::new("."));
    let _ = fs::create_dir_all(parent);
    let fname = queue_path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "media-queue.json".to_owned());
    let lock_path = parent.join(format!(".{fname}.lock"));
    let _guard = file_lock(&lock_path, true, Duration::from_secs(10)).ok();
    f()
}

pub fn enqueue_media_job(queue_path: &Path, job: &Value) -> Result<usize, String> {
    with_queue_lock(queue_path, || {
        let mut items = load_normalized_media_queue(queue_path);
        let obj = job
            .as_object()
            .ok_or_else(|| "Media queue jobs must be objects.".to_owned())?;
        let source =
            clean_media_source(obj.get("source").and_then(Value::as_str).unwrap_or(""), obj)?;
        let mut kinds: Vec<String> = obj
            .get("media")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(|s| s.trim().to_owned())
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        if kinds.is_empty()
            && let Some(k) = obj
                .get("kind")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
        {
            kinds.push(k.to_owned());
        }
        if kinds.is_empty() {
            kinds.push("cover".to_owned());
        }
        for media_kind in kinds {
            valid_media_kind(&media_kind)?;
            let mut copy = obj.clone();
            copy.insert("source".into(), Value::String(source.clone()));
            copy.insert("kind".into(), Value::String(media_kind.clone()));
            copy.insert("media".into(), json!([media_kind]));
            let normalized = normalize_media_queue_item(&Value::Object(copy))?;
            let key = (
                normalized["game_id"].as_str().unwrap_or("").to_owned(),
                normalized["source"].as_str().unwrap_or("").to_owned(),
                normalized["kind"].as_str().unwrap_or("").to_owned(),
                normalized["variant"].as_str().unwrap_or("").to_owned(),
            );
            let ow = normalized["overwrite"].as_bool().unwrap_or(false);
            let mut replaced = false;
            for existing in &mut items {
                let ek = (
                    existing["game_id"].as_str().unwrap_or("").to_owned(),
                    existing["source"].as_str().unwrap_or("").to_owned(),
                    existing["kind"].as_str().unwrap_or("").to_owned(),
                    existing["variant"].as_str().unwrap_or("").to_owned(),
                );
                if ek == key && existing["overwrite"].as_bool().unwrap_or(false) == ow {
                    *existing = normalized.clone();
                    replaced = true;
                    break;
                }
            }
            if !replaced {
                if items.len() >= MEDIA_QUEUE_MAX {
                    return Err(format!("Media queue is full ({MEDIA_QUEUE_MAX} items)."));
                }
                items.push(normalized);
            }
        }
        save_media_queue(queue_path, &items)?;
        Ok(items.len())
    })
}

pub fn retry_media_queue_item(queue_path: &Path, item_id: &str) -> bool {
    with_queue_lock(queue_path, || {
        let mut items = load_normalized_media_queue(queue_path);
        let mut changed = false;
        for item in &mut items {
            if item.get("id").and_then(Value::as_str) == Some(item_id)
                && let Some(m) = item.as_object_mut()
            {
                m.insert("state".into(), Value::String("queued".to_owned()));
                m.insert("attempts".into(), json!(0));
                m.insert("last_error".into(), Value::String(String::new()));
                m.insert("next_attempt_at".into(), json!(0.0));
                changed = true;
            }
        }
        if changed {
            let _ = save_media_queue(queue_path, &items);
        }
        changed
    })
}

pub fn media_queue_snapshot(
    queue_path: &Path,
    running: bool,
    paused: bool,
    completed: usize,
) -> Value {
    let items = load_normalized_media_queue(queue_path);
    let failed = items
        .iter()
        .filter(|i| i.get("state").and_then(Value::as_str) == Some("failed"))
        .count();
    let queued = items.len().saturating_sub(failed);
    json!({
        "items": items,
        "queue": items,
        "running": running,
        "paused": paused,
        "completed": completed,
        "failed": failed,
        "counts": {
            "total": items.len(),
            "queued": queued,
            "failed": failed,
            "completed": completed,
        }
    })
}

fn download_media_for_item(
    app: &AppState,
    game: &Value,
    kind: &str,
    item: &Value,
    state: &Value,
) -> Result<String, String> {
    let source = item.get("source").and_then(Value::as_str).unwrap_or("");
    let media_root = app.data_dir.join("media");
    let database_path = app.data_dir.join("metadata").join("launchbox.db");
    match source {
        "launchbox" => {
            if !database_path.is_file() {
                return Err("The LaunchBox metadata database is not installed.".to_owned());
            }
            let db_id = game
                .get("launchbox_db_id")
                .and_then(|v| match v {
                    Value::Number(n) => n.as_i64(),
                    Value::String(s) => s.trim().parse::<i64>().ok(),
                    _ => None,
                })
                .ok_or_else(|| "Game has no LaunchBox database id.".to_owned())?;
            // `poster`/`square` are their own `media_type_map` entries now, so a
            // poster job no longer downloads into (and can no longer overwrite)
            // the game's `cover` file (PP-260).
            let download_kind = kind;
            let mut copy = game.as_object().cloned().unwrap_or_default();
            apply_game_metadata(
                &mut copy,
                &database_path,
                db_id,
                &[download_kind.to_owned()],
                &media_root,
                item.get("overwrite")
                    .and_then(Value::as_bool)
                    .unwrap_or(false),
                None,
            )?;
            if download_kind == "screenshots" {
                let existing: HashSet<&str> = game
                    .get("screenshots")
                    .and_then(Value::as_array)
                    .map(|a| a.iter().filter_map(Value::as_str).collect())
                    .unwrap_or_default();
                if let Some(arr) = copy.get("screenshots").and_then(Value::as_array) {
                    for p in arr {
                        if let Some(ps) = p.as_str()
                            && !existing.contains(ps)
                        {
                            return Ok(ps.to_owned());
                        }
                    }
                }
                Ok(String::new())
            } else {
                let new_val = copy
                    .get(download_kind)
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let old_val = game.get(kind).and_then(Value::as_str).unwrap_or("");
                if !new_val.is_empty() && new_val != old_val {
                    Ok(new_val.to_owned())
                } else {
                    Ok(String::new())
                }
            }
        }
        "emumovies" => {
            let (u, p) = load_emumovies_credentials(&app.data_dir);
            download_emumovies_media(game, &u, &p, &media_root, kind)
        }
        "steamgriddb" => {
            let gid = game
                .get("steamgrid_id")
                .or_else(|| game.get("steamgriddb_id"))
                .and_then(|v| match v {
                    Value::Number(n) => n.as_i64(),
                    Value::String(s) => s.trim().parse::<i64>().ok(),
                    _ => None,
                })
                .ok_or_else(|| "Game has no SteamGridDB match.".to_owned())?;
            let info = steamgrid::game_info(gid, Some(&app.data_dir.join("cache")))?;
            let url = info
                .get("media")
                .and_then(Value::as_array)
                .and_then(|arr| {
                    arr.iter()
                        .find(|e| e.get("kind").and_then(Value::as_str) == Some(kind))
                })
                .and_then(|e| e.get("url"))
                .and_then(Value::as_str)
                .ok_or_else(|| format!("SteamGridDB has no {kind} artwork."))?;
            let ext = ext_from_url(url, ".jpg");
            download_candidate_media(
                url,
                kind,
                &media_root.join("steamgriddb").join(media_slug(game)),
                Some(&format!("{kind}{ext}")),
            )
        }
        "screenscraper" | "igdb" => {
            let cands = search_all(state, &database_path, game, Some(&[source.to_owned()]), 5);
            for cand in cands {
                if let Some(urls) = cand
                    .get("media")
                    .and_then(|m| m.get(kind))
                    .and_then(Value::as_array)
                {
                    for u in urls {
                        if let Some(us) = u.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                            let ext = ext_from_url(us, ".jpg");
                            return download_candidate_media(
                                us,
                                kind,
                                &media_root.join(source).join(media_slug(game)),
                                Some(&format!("{kind}{ext}")),
                            );
                        }
                    }
                }
            }
            Err(format!("{source} has no {kind} media for this game."))
        }
        s if s.starts_with("plugin:") => {
            let plugin_id = s.strip_prefix("plugin:").unwrap_or("").trim();
            if plugin_id.is_empty()
                || plugin_id == "."
                || plugin_id == ".."
                || !plugin_id
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
            {
                return Err("Invalid plugin media source.".to_owned());
            }
            let url = item
                .get("url")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|u| !u.is_empty())
                .ok_or_else(|| format!("Plugin {plugin_id} media item is missing a URL."))?;
            let ext = ext_from_url(url, ".jpg");
            let variant = item
                .get("variant")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|v| {
                    !v.is_empty()
                        && v.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                });
            let filename = match variant {
                Some(v) => format!("{kind}-{v}{ext}"),
                None => format!("{kind}{ext}"),
            };
            let dest_root = openbox_platform::contained_path(
                &media_root,
                &["plugins", plugin_id, &media_slug(game)],
            )
            .map_err(|_| "Plugin media path escapes media root.".to_owned())?;
            download_candidate_media(url, kind, &dest_root, Some(&filename))
        }
        other => Err(format!("Unsupported media source: {other}")),
    }
}

const MEDIA_SLUG_MAX_LEN: usize = 60;

pub struct MediaQueueWorker {
    running: AtomicBool,
    paused: AtomicBool,
    cancelled: AtomicBool,
    completed: AtomicUsize,
    failed: AtomicUsize,
    lock: Mutex<()>,
}

static MEDIA_QUEUE_WORKER: LazyLock<Arc<MediaQueueWorker>> = LazyLock::new(|| {
    Arc::new(MediaQueueWorker {
        running: AtomicBool::new(false),
        paused: AtomicBool::new(false),
        cancelled: AtomicBool::new(false),
        completed: AtomicUsize::new(0),
        failed: AtomicUsize::new(0),
        lock: Mutex::new(()),
    })
});

pub fn media_queue_worker_state() -> Value {
    let w = &*MEDIA_QUEUE_WORKER;
    json!({
        "running": w.running.load(Ordering::Acquire),
        "paused": w.paused.load(Ordering::Acquire),
        "cancelled": w.cancelled.load(Ordering::Acquire),
        "completed": w.completed.load(Ordering::Acquire),
        "failed": w.failed.load(Ordering::Acquire),
    })
}

pub fn pause_media_queue_worker() -> Value {
    MEDIA_QUEUE_WORKER.paused.store(true, Ordering::Release);
    media_queue_worker_state()
}

pub fn resume_media_queue_worker(app: Arc<AppState>) -> Value {
    MEDIA_QUEUE_WORKER.paused.store(false, Ordering::Release);
    MEDIA_QUEUE_WORKER.cancelled.store(false, Ordering::Release);
    start_media_queue_worker(app);
    media_queue_worker_state()
}

pub fn cancel_media_queue_worker() -> Value {
    MEDIA_QUEUE_WORKER.cancelled.store(true, Ordering::Release);
    MEDIA_QUEUE_WORKER.paused.store(false, Ordering::Release);
    media_queue_worker_state()
}

pub fn start_media_queue_worker(app: Arc<AppState>) {
    let w = Arc::clone(&*MEDIA_QUEUE_WORKER);
    {
        let _g = w.lock.lock();
        if w.running.swap(true, Ordering::AcqRel) {
            return;
        }
        w.cancelled.store(false, Ordering::Release);
        w.paused.store(false, Ordering::Release);
    }
    std::thread::Builder::new()
        .name("openbox-media-queue".into())
        .spawn(move || {
            let queue_path = app.data_dir.join("media-queue.json");
            loop {
                if w.cancelled.load(Ordering::Acquire) {
                    break;
                }
                if w.paused.load(Ordering::Acquire) {
                    std::thread::sleep(Duration::from_millis(500));
                    continue;
                }
                let processed = process_media_queue_once(&app, &queue_path, &w);
                if processed == 0 {
                    for _ in 0..5 {
                        if w.cancelled.load(Ordering::Acquire) {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(100));
                    }
                }
            }
            w.running.store(false, Ordering::Release);
        })
        .ok();
}

/// Readable, filesystem-safe, length-capped directory slug (NEW-RHD-06).
fn sanitize_slug_part(raw: &str) -> String {
    raw.chars()
        .filter(|c| c.is_alphanumeric() || matches!(c, '-' | '_' | ' '))
        .collect::<String>()
        .trim()
        .replace(' ', "-")
        .chars()
        .take(MEDIA_SLUG_MAX_LEN)
        .collect()
}

fn title_slug(name: &str, fallback: &str) -> String {
    let slug = sanitize_slug_part(name);
    if !slug.is_empty() {
        return slug;
    }
    let clean_fb = sanitize_slug_part(fallback);
    if !clean_fb.is_empty() {
        clean_fb
    } else {
        "game".to_owned()
    }
}

/// Title-readable but identity-unique media directory name.
///
/// A bare title collided across platforms (the SNES and Genesis *Aladdin*
/// overwrote each other's `cover.jpg`) and blew past the 255-byte filename
/// limit for long titles.  Matches `handlers/steamgrid.py::_media_root`: a
/// truncated slug plus a short hash of the stable game id.
fn media_slug(game: &Value) -> String {
    let stable_id = game
        .get("game_id")
        .or_else(|| game.get("id"))
        .map(|v| match v {
            Value::String(s) => s.trim().to_owned(),
            other => other.to_string(),
        })
        .unwrap_or_default();
    let fallback = if stable_id.is_empty() {
        "game"
    } else {
        stable_id.as_str()
    };
    let name = game.get("name").and_then(Value::as_str).unwrap_or(fallback);
    let digest = format!("{:x}", Sha256::digest(stable_id.as_bytes()));
    format!(
        "{}-{}",
        title_slug(name, fallback),
        &digest[..12.min(digest.len())]
    )
}

/// Per-run download caps from Settings (ADR 0080).
///
/// `media_download_limit` caps distinct games completed per processing run and
/// `media_download_limit_per_group` caps successes per `(platform, kind)`.
#[derive(Default)]
struct MediaRunLimits {
    limit: usize,
    per_group_limit: usize,
    completed_games: HashSet<String>,
    group_counts: HashMap<(String, String), usize>,
    group_cap_hit: bool,
}

impl MediaRunLimits {
    fn from_settings(state: &Value) -> Self {
        let settings = state.get("settings").cloned().unwrap_or(Value::Null);
        let cap = |key: &str| -> usize {
            settings
                .get(key)
                .and_then(Value::as_i64)
                .unwrap_or(0)
                .max(0) as usize
        };
        MediaRunLimits {
            limit: cap("media_download_limit"),
            per_group_limit: cap("media_download_limit_per_group"),
            ..MediaRunLimits::default()
        }
    }

    /// `true` once `media_download_limit` distinct games are done in this run.
    fn cap_exhausted(&self) -> bool {
        self.limit > 0 && self.completed_games.len() >= self.limit
    }

    /// `true` when a *new* game would exceed the distinct-game cap.
    fn game_cap_reached(&self, game_id: &str) -> bool {
        !self.completed_games.contains(game_id) && self.cap_exhausted()
    }

    /// `true` when this `(platform, kind)` group has no room left.
    fn group_cap_reached(&self, platform: &str, kind: &str) -> bool {
        if self.per_group_limit == 0 {
            return false;
        }
        let key = (platform.to_owned(), kind.to_owned());
        self.group_counts.get(&key).copied().unwrap_or(0) >= self.per_group_limit
    }

    /// Count one applied download.
    fn record(&mut self, game_id: &str, platform: &str, kind: &str) {
        self.completed_games.insert(game_id.to_owned());
        *self
            .group_counts
            .entry((platform.to_owned(), kind.to_owned()))
            .or_insert(0) += 1;
    }
}

fn process_media_queue_once(app: &AppState, queue_path: &Path, w: &MediaQueueWorker) -> usize {
    let Ok(state) = app.load_state_view() else {
        return 0;
    };
    let mut items = load_normalized_media_queue(queue_path);
    let now_secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    // `media_download_limit` / `media_download_limit_per_group` (ADR 0080) were
    // missing here entirely, so the Rust queue ignored both Settings values.
    let mut limits = MediaRunLimits::from_settings(&state);
    let mut processed = 0usize;
    let mut idx = 0usize;

    while idx < items.len() {
        if w.cancelled.load(Ordering::Acquire) || w.paused.load(Ordering::Acquire) {
            break;
        }
        let item = items[idx].clone();
        if item.get("state").and_then(Value::as_str) == Some("failed") {
            idx += 1;
            continue;
        }
        if item
            .get("next_attempt_at")
            .and_then(Value::as_f64)
            .unwrap_or(0.0)
            > now_secs
        {
            idx += 1;
            continue;
        }
        let gid = item.get("game_id").and_then(Value::as_str).unwrap_or("");
        let kind = item.get("kind").and_then(Value::as_str).unwrap_or("cover");
        if limits.game_cap_reached(gid) {
            break;
        }
        let overwrite = item
            .get("overwrite")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let game = state
            .get("games")
            .and_then(Value::as_array)
            .and_then(|arr| {
                arr.iter()
                    .find(|g| g.get("game_id").and_then(Value::as_str) == Some(gid))
            })
            .cloned();
        let Some(game) = game else {
            if let Some(m) = items[idx].as_object_mut() {
                m.insert(
                    "last_error".into(),
                    Value::String("Game is no longer in the library.".to_owned()),
                );
                m.insert("attempts".into(), json!(MEDIA_QUEUE_MAX_ATTEMPTS));
                m.insert("state".into(), Value::String("failed".to_owned()));
            }
            w.failed.fetch_add(1, Ordering::Relaxed);
            with_queue_lock(queue_path, || {
                let _ = save_media_queue(queue_path, &items);
            });
            idx += 1;
            continue;
        };
        let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
        if limits.group_cap_reached(platform, kind) {
            // Group exhausted: keep the item queued, remember that a group cap
            // fired so the outer worker loop parks instead of resetting limits (NEW-RHD-05).
            limits.group_cap_hit = true;
            idx += 1;
            continue;
        }
        // RH-89: skip network download when overwrite is false and target field is already set.
        let item_variant = item
            .get("variant")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let item_id = item
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let already_populated = if kind == "screenshots" {
            item_variant.is_empty()
                && game
                    .get("screenshots")
                    .and_then(Value::as_array)
                    .is_some_and(|a| !a.is_empty())
        } else {
            game.get(kind)
                .and_then(Value::as_str)
                .is_some_and(|s| !s.trim().is_empty())
        };
        let same_item = |cand: &Value| {
            if !item_id.is_empty() {
                cand.get("id").and_then(Value::as_str) == Some(item_id.as_str())
            } else {
                cand.get("game_id").and_then(Value::as_str) == Some(gid)
                    && cand.get("kind").and_then(Value::as_str) == Some(kind)
                    && cand.get("source").and_then(Value::as_str)
                        == item.get("source").and_then(Value::as_str)
                    && cand.get("variant").and_then(Value::as_str).unwrap_or("")
                        == item_variant.as_str()
            }
        };
        if !overwrite && already_populated {
            items.remove(idx);
            processed += 1;
            with_queue_lock(queue_path, || {
                let mut fresh = load_normalized_media_queue(queue_path);
                fresh.retain(|c| !same_item(c));
                let _ = save_media_queue(queue_path, &fresh);
            });
            continue;
        }
        match download_media_for_item(app, &game, kind, &item, &state) {
            Ok(path) => {
                if !path.is_empty() {
                    let gid_s = gid.to_owned();
                    let kind_s = kind.to_owned();
                    let path_s = path.clone();
                    let has_variant = !item_variant.is_empty();
                    let _ = app.transact_state(|st| {
                        if let Some(games) = st.get_mut("games").and_then(Value::as_array_mut)
                            && let Some(target) = games
                                .iter_mut()
                                .find(|g| g.get("game_id").and_then(Value::as_str) == Some(&gid_s))
                            && let Some(m) = target.as_object_mut()
                        {
                            if kind_s == "screenshots" {
                                let arr = m
                                    .entry("screenshots".to_owned())
                                    .or_insert_with(|| Value::Array(Vec::new()));
                                if !arr.is_array() {
                                    *arr = Value::Array(Vec::new());
                                }
                                if let Some(list) = arr.as_array_mut() {
                                    if overwrite && !has_variant {
                                        *list = vec![Value::String(path_s)];
                                    } else if !list.iter().any(|v| v.as_str() == Some(&path_s)) {
                                        list.push(Value::String(path_s));
                                    }
                                }
                            } else if overwrite
                                || m.get(&kind_s)
                                    .and_then(Value::as_str)
                                    .is_none_or(str::is_empty)
                            {
                                m.insert(kind_s, Value::String(path_s));
                            }
                        }
                        Ok(())
                    });
                    app.bump_media_epoch();
                    w.completed.fetch_add(1, Ordering::Relaxed);
                    limits.record(gid, platform, kind);
                }
                items.remove(idx);
                processed += 1;
                with_queue_lock(queue_path, || {
                    // RH-89: reload under the queue lock so concurrent enqueues survive.
                    let mut fresh = load_normalized_media_queue(queue_path);
                    fresh.retain(|c| !same_item(c));
                    let _ = save_media_queue(queue_path, &fresh);
                });
            }
            Err(err) => {
                let attempts =
                    (item.get("attempts").and_then(Value::as_u64).unwrap_or(0) + 1) as usize;
                let err_trunc: String = err.chars().take(500).collect();
                let next_at = if attempts >= MEDIA_QUEUE_MAX_ATTEMPTS {
                    None
                } else {
                    let delay = MEDIA_QUEUE_BACKOFF_SECS
                        [(attempts - 1).min(MEDIA_QUEUE_BACKOFF_SECS.len() - 1)]
                        as f64;
                    Some(now_secs + delay)
                };
                if let Some(m) = items[idx].as_object_mut() {
                    m.insert("attempts".into(), json!(attempts));
                    m.insert("last_error".into(), Value::String(err_trunc.clone()));
                    if let Some(na) = next_at {
                        m.insert("state".into(), Value::String("queued".to_owned()));
                        m.insert("next_attempt_at".into(), json!(na));
                    } else {
                        m.insert("state".into(), Value::String("failed".to_owned()));
                        w.failed.fetch_add(1, Ordering::Relaxed);
                    }
                }
                with_queue_lock(queue_path, || {
                    let mut fresh = load_normalized_media_queue(queue_path);
                    if let Some(m) = fresh
                        .iter_mut()
                        .find(|c| same_item(c))
                        .and_then(Value::as_object_mut)
                    {
                        m.insert("attempts".into(), json!(attempts));
                        m.insert("last_error".into(), Value::String(err_trunc.clone()));
                        if let Some(na) = next_at {
                            m.insert("state".into(), Value::String("queued".to_owned()));
                            m.insert("next_attempt_at".into(), json!(na));
                        } else {
                            m.insert("state".into(), Value::String("failed".to_owned()));
                        }
                    }
                    let _ = save_media_queue(queue_path, &fresh);
                });
                idx += 1;
            }
        }
    }
    if limits.cap_exhausted() || limits.group_cap_hit {
        // A per-run cap that the daemon loop restarts every ~100 ms is no cap at
        // all: park the worker on its pause flag until resume clears it, exactly
        // like the Python worker (NEW-RHD-05).
        w.paused.store(true, Ordering::Release);
    }
    processed
}

// ── Steam / GOG / Bezel / Screenshot / Media Pack helpers ──────────────────

fn html_unescape_basic(s: &str) -> String {
    s.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&apos;", "'")
        .replace("&nbsp;", " ")
}

pub fn update_steam_metadata(game: &mut Map<String, Value>, data_dir: &Path) -> Result<(), String> {
    let app_id = game
        .get("steam_app_id")
        .and_then(|v| match v {
            Value::String(s) => Some(s.clone()),
            Value::Number(n) => Some(n.to_string()),
            _ => None,
        })
        .unwrap_or_default();
    if app_id.is_empty() || !app_id.bytes().all(|b| b.is_ascii_digit()) {
        return Err("This game has no Steam App ID.".to_owned());
    }
    let url = format!("https://store.steampowered.com/api/appdetails?appids={app_id}");
    let payload = http_get_json(
        &url,
        &[("User-Agent", "OpenBox/1".to_owned())],
        HttpRequestOpts::new(15, 4 * 1024 * 1024),
    )?;
    let rec = payload.get(&app_id).and_then(Value::as_object);
    if !rec
        .and_then(|r| r.get("success"))
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return Err("Steam did not return metadata for this game.".to_owned());
    }
    let data = rec
        .and_then(|r| r.get("data"))
        .and_then(Value::as_object)
        .ok_or_else(|| "Steam did not return metadata for this game.".to_owned())?;
    if let Some(name) = data
        .get("name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        game.insert("name".into(), Value::String(name.to_owned()));
    }
    let devs = data
        .get("developers")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ")
        })
        .unwrap_or_default();
    let pubs = data
        .get("publishers")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ")
        })
        .unwrap_or_default();
    let genres = data
        .get("genres")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|it| it.get("description").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join(", ")
        })
        .unwrap_or_default();
    let year = data
        .get("release_date")
        .and_then(|r| r.get("date"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let raw_desc = data
        .get("short_description")
        .and_then(Value::as_str)
        .unwrap_or("");
    let desc = html_unescape_basic(&HTML_TAG_RE.replace_all(raw_desc, ""));

    game.insert("developer".into(), Value::String(devs));
    game.insert("publisher".into(), Value::String(pubs));
    game.insert("genre".into(), Value::String(genres));
    game.insert("year".into(), Value::String(year.to_owned()));
    game.insert("description".into(), Value::String(desc));

    let media = data_dir.join("media").join("steam").join(&app_id);
    let cover_url = format!(
        "https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_600x900_2x.jpg"
    );
    if let Ok(path) = download_file_sync(
        &cover_url,
        &media.join("cover.jpg"),
        &["image/"],
        32 * 1024 * 1024,
        15,
        &[],
    ) {
        game.insert(
            "cover".into(),
            Value::String(path.to_string_lossy().into_owned()),
        );
    }
    if let Some(header) = data.get("header_image").and_then(Value::as_str)
        && !header.is_empty()
        && let Ok(path) = download_file_sync(
            header,
            &media.join("background.jpg"),
            &["image/"],
            32 * 1024 * 1024,
            15,
            &[],
        )
    {
        game.insert(
            "background".into(),
            Value::String(path.to_string_lossy().into_owned()),
        );
    }
    Ok(())
}

pub fn download_steam_trailer(
    game: &mut Map<String, Value>,
    media_root: &Path,
) -> Result<String, String> {
    let app_id = game
        .get("steam_app_id")
        .and_then(|v| match v {
            Value::String(s) => Some(s.clone()),
            Value::Number(n) => Some(n.to_string()),
            _ => None,
        })
        .unwrap_or_default();
    if app_id.is_empty() || !app_id.bytes().all(|b| b.is_ascii_digit()) {
        return Err("Steam App ID required for trailer download.".to_owned());
    }
    let url = format!("https://store.steampowered.com/api/appdetails?appids={app_id}");
    let payload = http_get_json(
        &url,
        &[("User-Agent", "OpenBox/1".to_owned())],
        HttpRequestOpts::new(20, 4 * 1024 * 1024),
    )?;
    let rec = payload.get(&app_id).and_then(Value::as_object);
    if !rec
        .and_then(|r| r.get("success"))
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return Err("Steam did not return app details.".to_owned());
    }
    let movies = rec
        .and_then(|r| r.get("data"))
        .and_then(|d| d.get("movies"))
        .and_then(Value::as_array)
        .filter(|a| !a.is_empty())
        .ok_or_else(|| "Steam returned no trailers for this game.".to_owned())?;
    let movie = &movies[0];
    let mp4 = movie
        .get("mp4")
        .and_then(Value::as_object)
        .and_then(|m| m.values().filter_map(Value::as_str).find(|s| !s.is_empty()))
        .or_else(|| {
            movie
                .get("webm")
                .and_then(|w| w.get("max"))
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
        })
        .ok_or_else(|| "Steam trailer URL was missing.".to_owned())?;
    let dest = media_root.join("steam").join(&app_id).join("trailer.mp4");
    let saved = download_bytes_sync(mp4, &dest)?;
    game.insert("video_trailer".into(), Value::String(saved.clone()));
    Ok(saved)
}

pub fn download_gog_media(game: &mut Map<String, Value>, media_root: &Path) -> Result<(), String> {
    let app_id = game
        .get("heroic_app_id")
        .or_else(|| game.get("gog_id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    if app_id.is_empty() {
        return Err("Heroic/GOG app id required.".to_owned());
    }
    let slug = app_id.replace("gog_", "");
    if slug.is_empty()
        || slug == "."
        || slug == ".."
        || slug.len() > 120
        || !slug
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
    {
        return Err("GOG app id is invalid.".to_owned());
    }
    let url = format!(
        "https://embed.gog.com/games/ajax/filtered?mediaType=game&search={}",
        quote_path(&slug)
    );
    let payload = http_get_json(
        &url,
        &[("User-Agent", "OpenBox/1".to_owned())],
        HttpRequestOpts::new(20, 4 * 1024 * 1024),
    )?;
    let products = payload
        .get("products")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let product = products
        .iter()
        .find(|it| {
            let id_s = it
                .get("id")
                .map(|v| match v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                })
                .unwrap_or_default();
            let pslug = it.get("slug").and_then(Value::as_str).unwrap_or("");
            id_s == slug || pslug.contains(&slug)
        })
        .ok_or_else(|| "GOG metadata lookup returned no product.".to_owned())?;
    let gog_base = media_root.join("gog");
    let root = openbox_platform::contained_path(&gog_base, &[&slug])
        .map_err(|_| "GOG media path escapes the media root.".to_owned())?;
    if root == openbox_platform::resolve_non_strict(&gog_base) {
        return Err("GOG app id is invalid.".to_owned());
    }
    if let Some(img) = product
        .get("img")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        let img_url = if img.starts_with("//") {
            format!("https:{img}")
        } else {
            img.to_owned()
        };
        let p = download_bytes_sync(&img_url, &root.join("cover.jpg"))?;
        game.insert("cover".into(), Value::String(p));
    }
    if let Some(bg) = product
        .get("background")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        let bg_url = if bg.starts_with("//") {
            format!("https:{bg}")
        } else {
            bg.to_owned()
        };
        let p = download_bytes_sync(&bg_url, &root.join("background.jpg"))?;
        game.insert("background".into(), Value::String(p));
    }
    Ok(())
}

pub fn bezel_repo_for(platform: &str) -> Option<&'static str> {
    match platform {
        "NES" => Some("thebezelproject/bezelproject-NintendoEntertainmentSystem"),
        "SNES" => Some("thebezelproject/bezelproject-SuperNintendoEntertainmentSystem"),
        "Nintendo 64" => Some("thebezelproject/bezelproject-Nintendo64"),
        "Game Boy Advance" => Some("thebezelproject/bezelproject-GameBoyAdvance"),
        "Sega Genesis" => Some("thebezelproject/bezelproject-SegaMegadrive"),
        "PlayStation" => Some("thebezelproject/bezelproject-SonyPlayStation"),
        "Arcade" => Some("thebezelproject/bezelproject-MAME"),
        _ => None,
    }
}

pub fn download_bezel(platform: &str, dest_dir: &Path) -> Result<String, String> {
    let Some(repo) = bezel_repo_for(platform) else {
        return Err(format!("No Bezel Project mapping for {platform}."));
    };
    fs::create_dir_all(dest_dir).map_err(|e| e.to_string())?;
    let safe_plat = platform.replace(' ', "_");
    let archive = dest_dir.join(format!("{safe_plat}-bezels.zip"));
    let url = format!("https://codeload.github.com/{repo}/zip/refs/heads/master");
    download_file_sync(&url, &archive, &[], 512 * 1024 * 1024, 120, &[])?;
    let extract_to = dest_dir.join(&safe_plat);
    if fs::symlink_metadata(&extract_to)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err("Bezel extraction destination may not be a symlink.".to_owned());
    }
    if extract_to.exists() && !extract_to.is_dir() {
        return Err(format!(
            "Bezel extraction destination {} is not a directory.",
            extract_to.display()
        ));
    }
    // Unique staging dir: two concurrent downloads for one platform used to share
    // `.{safe_plat}.extracting`, so the loser's cleanup deleted the winner's
    // extraction (and a stale/broken-symlink leftover made `create_dir_all` fail).
    let staging = tempfile::Builder::new()
        .prefix(&format!(".{safe_plat}.extracting-"))
        .tempdir_in(dest_dir)
        .map_err(|e| e.to_string())?
        .keep();
    let res = File::open(&archive)
        .map_err(|e| e.to_string())
        .and_then(|f| safe_zip_extract(f, &staging, ArchiveLimits::default()));
    if let Err(err) = res {
        let _ = fs::remove_dir_all(&staging);
        return Err(err);
    }
    // Promote atomically, keeping the working set until the rename lands: the old
    // directory moves aside first and is restored if the promotion fails.
    let previous = if extract_to.exists() {
        let backup = tempfile::Builder::new()
            .prefix(&format!(".{safe_plat}.previous-"))
            .tempdir_in(dest_dir)
            .map_err(|e| e.to_string())?
            .keep();
        fs::remove_dir(&backup).map_err(|e| e.to_string())?;
        if let Err(err) = fs::rename(&extract_to, &backup) {
            let _ = fs::remove_dir_all(&staging);
            return Err(err.to_string());
        }
        Some(backup)
    } else {
        None
    };
    if let Err(err) = fs::rename(&staging, &extract_to) {
        if let Some(backup) = previous {
            let _ = fs::rename(&backup, &extract_to);
        }
        let _ = fs::remove_dir_all(&staging);
        return Err(err.to_string());
    }
    if let Some(backup) = previous {
        let _ = fs::remove_dir_all(&backup);
    }
    Ok(extract_to.to_string_lossy().into_owned())
}

pub fn capture_screenshot(dest_path: &Path, window_hint: &str) -> Result<String, String> {
    if let Some(p) = dest_path.parent() {
        fs::create_dir_all(p).map_err(|e| e.to_string())?;
    }
    let dest_s = dest_path.to_string_lossy().into_owned();
    let window = !window_hint.is_empty();
    let mut commands: Vec<Vec<String>> = Vec::new();
    #[cfg(target_os = "macos")]
    {
        if which("screencapture").is_some() {
            commands.push(vec!["screencapture".into(), "-x".into(), dest_s.clone()]);
        }
    }
    if which("gnome-screenshot").is_some() {
        if window {
            commands.push(vec![
                "gnome-screenshot".into(),
                "-w".into(),
                "-f".into(),
                dest_s.clone(),
            ]);
        } else {
            commands.push(vec!["gnome-screenshot".into(), "-f".into(), dest_s.clone()]);
        }
    }
    if which("spectacle").is_some() {
        // `-b` (background) is independent of the capture mode: without it
        // Spectacle opens its interactive GUI and blocks until the timeout.
        commands.push(vec![
            "spectacle".into(),
            "-b".into(),
            if window { "-a" } else { "-f" }.into(),
            "-n".into(),
            "-o".into(),
            dest_s.clone(),
        ]);
    }
    if which("scrot").is_some() {
        if window {
            commands.push(vec!["scrot".into(), "-u".into(), dest_s.clone()]);
        } else {
            commands.push(vec!["scrot".into(), dest_s.clone()]);
        }
    }
    if which("import").is_some() {
        commands.push(vec![
            "import".into(),
            "-window".into(),
            "root".into(),
            dest_s.clone(),
        ]);
    }
    let mut last_err = None;
    for cmd in commands {
        let mut proc = std::process::Command::new(&cmd[0]);
        proc.args(&cmd[1..]);
        match openbox_platform::run_command_timeout(proc, Duration::from_secs(15), 256 * 1024) {
            Ok(out) if out.status.success() && dest_path.is_file() => return Ok(dest_s),
            Ok(out) => {
                last_err = Some(String::from_utf8_lossy(&out.stderr).trim().to_owned());
            }
            Err(e) => {
                last_err = Some(e.to_string());
            }
        }
    }
    Err(last_err.filter(|s| !s.is_empty()).unwrap_or_else(|| {
        "No screenshot tool found (gnome-screenshot, spectacle, scrot, or ImageMagick import)."
            .to_owned()
    }))
}

pub fn apply_media_pack(state: &mut Value, pack_id: &str) -> Result<Value, String> {
    let packs = [
        json!({
            "id": "clear-logos-default",
            "name": "Platform Clear Logos",
            "description": "High-contrast platform logos for sidebar and Big Box hybrid views.",
            "kinds": ["platform_logo"],
        }),
        json!({
            "id": "controller-xbox",
            "name": "Xbox Controller Prompts",
            "description": "Xbox-style button prompts for Big Box status hints.",
            "kinds": ["controller_art"],
            "mapping_hint": "A Play · B Back · X Favorite · Y Menu",
        }),
        json!({
            "id": "controller-playstation",
            "name": "PlayStation Controller Prompts",
            "description": "PlayStation-style button prompts for Big Box status hints.",
            "kinds": ["controller_art"],
            "mapping_hint": "Cross Play · Circle Back · Square Favorite · Triangle Menu",
        }),
        json!({
            "id": "badges-core",
            "name": "Core Status Badges",
            "description": "Favorite, save, document, and progress badge styling pack.",
            "kinds": ["badges"],
        }),
    ];
    let pack = packs
        .into_iter()
        .find(|p| p.get("id").and_then(Value::as_str) == Some(pack_id))
        .ok_or_else(|| "Unknown media pack.".to_owned())?;
    if let Some(obj) = state.as_object_mut() {
        let settings = obj
            .entry("settings".to_owned())
            .or_insert_with(|| Value::Object(Map::new()));
        if let Some(sm) = settings.as_object_mut() {
            let active = sm
                .entry("active_media_packs".to_owned())
                .or_insert_with(|| Value::Array(Vec::new()));
            if let Some(arr) = active.as_array_mut()
                && !arr.iter().any(|v| v.as_str() == Some(pack_id))
            {
                arr.push(Value::String(pack_id.to_owned()));
            }
            if pack
                .get("kinds")
                .and_then(Value::as_array)
                .is_some_and(|k| k.iter().any(|v| v.as_str() == Some("controller_art")))
            {
                sm.insert(
                    "controller_prompt_pack".into(),
                    Value::String(pack_id.to_owned()),
                );
                sm.insert(
                    "controller_prompt_hint".into(),
                    Value::String(
                        pack.get("mapping_hint")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    ),
                );
            }
        }
    }
    Ok(pack)
}

#[cfg(test)]
mod duplicate_media_tests {
    use super::*;

    fn write(path: &Path, bytes: &[u8]) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, bytes).unwrap();
    }

    #[test]
    fn aliases_of_one_file_are_never_a_duplicate_group() {
        let dir = tempfile::tempdir().unwrap();
        let media = dir.path().join("media");
        let original = media.join("cover.png");
        write(&original, b"same-bytes");
        let alias = media.join("link.png");
        std::fs::hard_link(&original, &alias).unwrap();
        let games = vec![
            json!({"game_id": "g1", "cover": original.to_string_lossy()}),
            json!({"game_id": "g2", "cover": alias.to_string_lossy()}),
        ];
        let groups = find_duplicate_media(&games, std::slice::from_ref(&media));
        assert!(
            groups.is_empty(),
            "same inode must not form a group: {groups:?}"
        );
    }

    #[test]
    fn cleanup_skips_the_keep_inode_and_outside_roots() {
        let dir = tempfile::tempdir().unwrap();
        let media = dir.path().join("media");
        let outside = dir.path().join("outside");
        let keep = media.join("keep.png");
        let duplicate = media.join("dup.png");
        let external = outside.join("external.png");
        write(&keep, b"identical");
        write(&duplicate, b"identical");
        write(&external, b"identical");
        let keep_alias = media.join("keep-alias.png");
        std::fs::hard_link(&keep, &keep_alias).unwrap();
        let groups = vec![json!({
            "keep": keep.to_string_lossy(),
            "duplicates": [
                keep_alias.to_string_lossy(),
                duplicate.to_string_lossy(),
                external.to_string_lossy()
            ]
        })];
        let deleted = cleanup_duplicates(&groups, false, std::slice::from_ref(&media));
        assert_eq!(
            deleted.len(),
            1,
            "only the in-root duplicate may go: {deleted:?}"
        );
        assert!(keep.exists(), "kept file must survive");
        assert!(keep_alias.exists(), "same-inode alias must survive");
        assert!(external.exists(), "outside-root file must survive");
        assert!(!duplicate.exists());
    }
}

#[cfg(test)]
mod media_queue_tests {
    use serde_json::json;

    use super::*;

    /// PP-182: several URLs of one kind need distinct identity, or the last one
    /// replaces the others under the `(game_id, source, kind)` key.
    #[test]
    fn queue_variant_keeps_multi_value_kind_entries_apart() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("media-queue.json");
        for (url, variant) in [
            ("https://img.example/1.png", "aaa"),
            ("https://img.example/2.png", "bbb"),
        ] {
            enqueue_media_job(
                &path,
                &json!({
                    "game_id": "g1",
                    "source": "plugin:vendor.meta",
                    "kind": "screenshots",
                    "url": url,
                    "variant": variant,
                }),
            )
            .unwrap();
        }
        let items = load_normalized_media_queue(&path);
        assert_eq!(items.len(), 2, "both screenshots must survive: {items:?}");
        assert_ne!(items[0]["id"], items[1]["id"]);
        assert_eq!(items[0]["variant"], "aaa");

        // A single-value kind still replaces its previous entry.
        for url in ["https://img.example/a.jpg", "https://img.example/b.jpg"] {
            enqueue_media_job(
                &path,
                &json!({
                    "game_id": "g1",
                    "source": "plugin:vendor.meta",
                    "kind": "cover",
                    "url": url,
                }),
            )
            .unwrap();
        }
        let items = load_normalized_media_queue(&path);
        let covers: Vec<&Value> = items
            .iter()
            .filter(|item| item["kind"] == "cover")
            .collect();
        assert_eq!(covers.len(), 1);
        assert_eq!(covers[0]["url"], "https://img.example/b.jpg");
    }

    // ── PP-195: media directories are identity-unique and length-capped ─────
    #[test]
    fn media_slug_is_stable_and_distinct_per_game_identity() {
        let snes = media_slug(&json!({"game_id": "snes-aladdin", "name": "Aladdin"}));
        let genesis = media_slug(&json!({"game_id": "genesis-aladdin", "name": "Aladdin"}));
        assert_ne!(snes, genesis, "same title must not share a directory");
        assert!(snes.starts_with("Aladdin-"), "{snes}");
        assert_eq!(
            snes,
            media_slug(&json!({"game_id": "snes-aladdin", "name": "Aladdin"})),
            "slug must be deterministic"
        );
        // Exact parity with `parity_media._media_slug`: sha256(stable id)[:12].
        assert_eq!(snes, "Aladdin-9baa1b9706f0");
        assert_eq!(
            media_slug(&json!({"id": 0, "name": "Smash"})),
            media_slug(&json!({"id": 0, "name": "Smash"}))
        );
    }

    #[test]
    fn media_slug_caps_long_titles_and_falls_back_without_a_name() {
        let long = media_slug(&json!({"game_id": "x", "name": "A".repeat(400)}));
        assert!(
            long.len() <= MEDIA_SLUG_MAX_LEN + 13,
            "{} chars",
            long.len()
        );
        let unnamed = media_slug(&json!({"game_id": "abc"}));
        assert!(unnamed.starts_with("abc-"), "{unnamed}");
        assert!(!media_slug(&json!({"name": "Dr. Mario"})).is_empty());
    }

    // ── PP-195: media_download_limit is enforced per run ───────────────────
    #[test]
    fn distinct_game_cap_stops_a_run() {
        let mut limits = MediaRunLimits::from_settings(&json!({
            "settings": {"media_download_limit": 2}
        }));
        assert!(!limits.game_cap_reached("g1"));
        limits.record("g1", "SNES", "cover");
        assert!(!limits.game_cap_reached("g2"));
        assert!(!limits.cap_exhausted());
        limits.record("g2", "SNES", "background");
        assert!(limits.cap_exhausted());
        assert!(limits.game_cap_reached("g3"));
        // A repeat of a game already completed this run is not a new game.
        assert!(!limits.game_cap_reached("g1"));
    }

    #[test]
    fn per_group_cap_is_tracked_per_platform_and_kind() {
        let mut limits = MediaRunLimits::from_settings(&json!({
            "settings": {"media_download_limit_per_group": 1}
        }));
        assert!(!limits.group_cap_reached("SNES", "cover"));
        limits.record("g1", "SNES", "cover");
        assert!(limits.group_cap_reached("SNES", "cover"));
        assert!(!limits.group_cap_reached("SNES", "background"));
        assert!(!limits.group_cap_reached("Genesis", "cover"));
    }

    #[test]
    fn zero_limits_mean_unlimited() {
        let limits = MediaRunLimits::from_settings(&json!({"settings": {}}));
        assert!(!limits.cap_exhausted());
        assert!(!limits.game_cap_reached("anything"));
        assert!(!limits.group_cap_reached("SNES", "cover"));
        // A missing settings block behaves the same.
        let limits = MediaRunLimits::from_settings(&json!({}));
        assert!(!limits.cap_exhausted());
        assert!(!limits.group_cap_reached("SNES", "cover"));
    }
}

#[cfg(test)]
mod pp260_tests {
    use super::*;
    use crate::lbdb::media_type_map;

    /// A non-overwrite and an overwrite job for one kind are both kept, so the
    /// shared `mq-` id made two queue rows indistinguishable (PP-260).
    #[test]
    fn overwrite_jobs_get_their_own_queue_id() {
        let plain = media_item_id("g1", "launchbox", "cover", "", false);
        let overwrite = media_item_id("g1", "launchbox", "cover", "", true);
        assert_ne!(plain, overwrite);
        // Non-overwrite ids stay stable: existing queues keep their ids.
        assert_eq!(plain, media_item_id("g1", "launchbox", "cover", "", false));
        let variant = media_item_id("g1", "launchbox", "cover", "second", false);
        assert_ne!(plain, variant);
        assert_ne!(
            variant,
            media_item_id("g1", "launchbox", "cover", "second", true)
        );
    }

    /// `plugin:../../x` used to be accepted and split into a plugin id at download
    /// time, naming a directory outside the plugins root (PP-260).
    #[test]
    fn a_plugin_source_must_be_a_safe_identifier() {
        let empty = Map::new();
        assert_eq!(
            clean_media_source("plugin:my.plugin", &empty).unwrap(),
            "plugin:my.plugin"
        );
        assert!(clean_media_source("plugin:../../x", &empty).is_err());
        assert!(clean_media_source("plugin:with/slash", &empty).is_err());
        assert!(clean_media_source("plugin:", &empty).is_err());
    }

    /// PP-260: `poster`/`square` are downloadable kinds of their own, so a poster
    /// job no longer overwrites (or copies) the game's `cover` file.
    #[test]
    fn poster_and_square_have_their_own_media_type_entries() {
        let poster = media_type_map()
            .iter()
            .find(|(k, _)| *k == "poster")
            .map(|(_, types)| *types);
        let square = media_type_map()
            .iter()
            .find(|(k, _)| *k == "square")
            .map(|(_, types)| *types);
        assert_eq!(poster, Some(&["Box - Front"][..]));
        assert_eq!(square, Some(&["Icon", "Box - Front"][..]));
    }
}
