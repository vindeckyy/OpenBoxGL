//! Save Vault — indexed, retained, SHA-256-verified save-file snapshots (`pkg/parity/parity_save_vault.py`, ADR 0109).

use std::collections::{HashMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::UNIX_EPOCH;

use jiff::Timestamp;
use openbox_core::ApiError;
use openbox_io::{atomic_write_text, fsync_directory};
use openbox_platform::{path_identity_fold, user_symlink_component};
use openbox_runtime::ProcessRegistry;
use parking_lot::ReentrantMutex;
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::saves::{
    SAVE_SYNC_LOCK, discover_save_paths, expand_user_path, extra_save_candidates, file_mode_bits,
    file_sha256, reject_symlink_components, resolve_non_strict, save_source_for, set_mode,
};

pub const VAULT_DIR_NAME: &str = "save-vault";
pub const INDEX_FILE_NAME: &str = "index.json";
pub const SNAPSHOT_FILE_NAME: &str = "snapshot.json";
pub const INDEX_FORMAT: i64 = 1;
pub const SNAPSHOT_FORMAT: i64 = 1;
pub const DEFAULT_KEEP: usize = 5;
pub const MAX_KEEP: usize = 50;
pub const MAX_SNAPSHOT_BYTES: u64 = 512 * 1024 * 1024;
pub const MAX_SNAPSHOT_FILES: usize = 5_000;
pub const SIZE_WARNING_BYTES: u64 = 5 * 1024 * 1024 * 1024;
pub const PREVIEW_BUCKET_LIMIT: usize = 200;
pub const FAILURE_SAMPLE_LIMIT: usize = 25;

pub struct CreateSnapshotOptions<'a, 'b> {
    pub trigger: &'a str,
    pub include_shared: Option<bool>,
    pub home: Option<&'a Path>,
    pub keep: Option<usize>,
    /// Server-issued launch_id carried ONLY on close-triggered snapshots when history is enabled.
    pub launch_id: Option<&'a str>,
    pub cancel_flag: Option<&'a AtomicBool>,
    pub progress_cb: Option<&'b mut dyn FnMut(usize, usize)>,
}

impl Default for CreateSnapshotOptions<'_, '_> {
    fn default() -> Self {
        Self {
            trigger: "manual",
            include_shared: None,
            home: None,
            keep: Some(DEFAULT_KEEP),
            launch_id: None,
            cancel_flag: None,
            progress_cb: None,
        }
    }
}

#[derive(Default)]
pub struct RestoreSnapshotOptions<'a, 'b> {
    pub dry_run: bool,
    pub skip_safety: bool,
    pub include_removals: bool,
    pub expected_preview_digest: Option<&'a str>,
    pub home: Option<&'a Path>,
    pub cancel_flag: Option<&'a AtomicBool>,
    pub progress_cb: Option<&'b mut dyn FnMut(usize, usize)>,
}

static VAULT_LOCK: LazyLock<ReentrantMutex<()>> = LazyLock::new(|| ReentrantMutex::new(()));
static SNAPSHOT_SEQ: AtomicU64 = AtomicU64::new(0);
static SAFE_KEY_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^A-Za-z0-9_.-]+").unwrap());

pub fn vault_dir_for(data_dir: &Path) -> PathBuf {
    data_dir.join(VAULT_DIR_NAME)
}

pub fn game_vault_key(game: &Value) -> String {
    let gid = game
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if !gid.is_empty() {
        let cleaned = SAFE_KEY_RE.replace_all(gid, "_");
        let trimmed = cleaned.trim_matches(|c| c == '.' || c == '_');
        if !trimmed.is_empty() {
            return trimmed.chars().take(80).collect();
        }
    }
    let name = game.get("name").and_then(Value::as_str).unwrap_or("");
    let platform = game.get("platform").and_then(Value::as_str).unwrap_or("");
    let mut hasher = Sha256::new();
    hasher.update(format!("{name}:{platform}").as_bytes());
    let hex_str = hex::encode(hasher.finalize());
    format!("g-{}", &hex_str[..16])
}

fn utc_iso(ts: Timestamp) -> String {
    let dt = jiff::tz::TimeZone::UTC.to_datetime(ts);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        dt.year(),
        dt.month(),
        dt.day(),
        dt.hour(),
        dt.minute(),
        dt.second()
    )
}

fn utc_compact(ts: Timestamp) -> String {
    let dt = jiff::tz::TimeZone::UTC.to_datetime(ts);
    format!(
        "{:04}{:02}{:02}T{:02}{:02}{:02}Z",
        dt.year(),
        dt.month(),
        dt.day(),
        dt.hour(),
        dt.minute(),
        dt.second()
    )
}

fn new_snapshot_id() -> String {
    let bytes = Uuid::new_v4();
    format!("snap-{}", &hex::encode(bytes.as_bytes())[..16])
}

fn empty_index() -> Value {
    json!({
        "format": INDEX_FORMAT,
        "last_auto_at": "",
        "snapshots": [],
    })
}

pub fn clamp_keep(val: Option<i64>, default: usize) -> usize {
    let n = val.unwrap_or(default as i64);
    n.clamp(1, MAX_KEEP as i64) as usize
}

fn reject_symlinks(path: &Path) -> Result<(), ApiError> {
    if let Err(err) = reject_symlink_components(path) {
        return Err(ApiError::vault_path_escape(err.to_string()));
    }
    if let Some(comp) = user_symlink_component(path) {
        return Err(ApiError::vault_path_escape(format!(
            "Save path may not contain symlinks: {}",
            comp.display()
        )));
    }
    Ok(())
}

fn validate_relpath(relpath: &str) -> Result<Vec<String>, ApiError> {
    if relpath.is_empty() || relpath.contains('\0') {
        return Err(ApiError::vault_path_escape(
            "Save relative path is invalid.",
        ));
    }
    if relpath.starts_with('/') || relpath.starts_with('\\') || relpath.contains('\\') {
        return Err(ApiError::vault_path_escape(format!(
            "Save relative path must be relative POSIX: {relpath}"
        )));
    }
    let parts: Vec<String> = relpath.split('/').map(str::to_owned).collect();
    if parts.is_empty() || parts.iter().any(|p| p.is_empty() || p == "." || p == "..") {
        return Err(ApiError::vault_path_escape(format!(
            "Save relative path escapes root: {relpath}"
        )));
    }
    if parts[0].contains(':') {
        return Err(ApiError::vault_path_escape(format!(
            "Save relative path may not contain a drive prefix: {relpath}"
        )));
    }
    Ok(parts)
}

fn resolve_contained_target(
    root: &Path,
    relpath: &str,
    is_file_root: bool,
) -> Result<PathBuf, ApiError> {
    let parts = validate_relpath(relpath)?;
    reject_symlinks(root)?;
    let resolved_root = resolve_non_strict(root);
    if is_file_root {
        let root_name = resolved_root
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("");
        if parts.len() != 1 || parts[0] != relpath || parts[0] != root_name {
            return Err(ApiError::vault_path_escape(format!(
                "Save restore target does not match file root: {relpath}"
            )));
        }
        reject_symlinks(&resolved_root)?;
        return Ok(resolved_root);
    }
    let mut joined = resolved_root.clone();
    for p in &parts {
        joined.push(p);
    }
    let target = resolve_non_strict(&joined);
    if target != resolved_root && !target.starts_with(&resolved_root) {
        return Err(ApiError::vault_path_escape(format!(
            "Save restore path escapes save root: {relpath}"
        )));
    }
    let mut cursor = resolved_root;
    for p in &parts {
        cursor.push(p);
        if cursor
            .symlink_metadata()
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false)
        {
            return Err(ApiError::vault_path_escape(format!(
                "Save restore target contains symlink: {}",
                cursor.display()
            )));
        }
    }
    Ok(target)
}

fn valid_snapshot_component(value: &str) -> bool {
    !value.is_empty()
        && !value.contains('/')
        && !value.contains('\\')
        && !value.contains('\0')
        && !value.contains(':')
        && value != "."
        && value != ".."
}

fn safe_snapshot_dir(
    vault_dir: &Path,
    game_key: &str,
    folder_name: &str,
) -> Result<PathBuf, ApiError> {
    // Both names come from the on-disk index; each must stay one component,
    // and the result must remain inside the vault (PP-01).
    if !valid_snapshot_component(folder_name) {
        return Err(ApiError::vault_path_escape("Invalid snapshot folder name."));
    }
    if !valid_snapshot_component(game_key) {
        return Err(ApiError::vault_path_escape("Invalid snapshot game key."));
    }
    reject_symlinks(vault_dir)?;
    let resolved_vault = resolve_non_strict(vault_dir);
    let base = resolve_non_strict(&resolved_vault.join(game_key));
    if base == resolved_vault || !base.starts_with(&resolved_vault) {
        return Err(ApiError::vault_path_escape(
            "Snapshot game key escapes vault directory.",
        ));
    }
    let candidate = resolve_non_strict(&base.join(folder_name));
    if !candidate.starts_with(&base) || candidate == base {
        return Err(ApiError::vault_path_escape(
            "Snapshot path escapes vault directory.",
        ));
    }
    reject_symlinks(&base)?;
    reject_symlinks(&candidate)?;
    Ok(candidate)
}

fn shared_path_key(raw: &str) -> String {
    // Compare shared paths by resolved identity, not raw text: configured
    // `save_paths` may use `~`, trailing separators, or alternate Windows
    // separators while `discover_save_paths` reports plain paths (RC-18).
    let resolved = resolve_non_strict(&expand_user_path(raw));
    path_identity_fold(&resolved.to_string_lossy())
}

fn shared_paths_for_game(game: &Value, home: Option<&Path>) -> HashSet<String> {
    let mut shared = HashSet::new();
    if let Some(sources) = game.get("save_sources").and_then(Value::as_object) {
        for (path, meta) in sources {
            if meta.get("shared").and_then(Value::as_bool).unwrap_or(false) {
                shared.insert(shared_path_key(path));
            }
        }
    }
    let mut items = discover_save_paths(game, home);
    items.extend(extra_save_candidates(game, home));
    for item in items {
        if item.get("shared").and_then(Value::as_bool).unwrap_or(false)
            && let Some(p) = item.get("path").and_then(Value::as_str)
            && !p.is_empty()
        {
            shared.insert(shared_path_key(p));
        }
    }
    shared
}

pub fn resolve_game_save_roots(
    game: &Value,
    include_shared: bool,
    home: Option<&Path>,
) -> Result<Vec<Value>, ApiError> {
    if !game.is_object() {
        return Err(ApiError::vault_no_saves(
            "No save paths discovered for this game.",
        ));
    }
    let shared_set = shared_paths_for_game(game, home);
    let mut candidates: Vec<(String, bool)> = Vec::new();
    let mut seen_raw: HashSet<String> = HashSet::new();

    if let Some(configured) = game.get("save_paths").and_then(Value::as_array) {
        for raw in configured {
            let text = raw.as_str().map(str::trim).unwrap_or("");
            if !text.is_empty() && seen_raw.insert(text.to_owned()) {
                let is_shared = shared_set.contains(&shared_path_key(text));
                candidates.push((text.to_owned(), is_shared));
            }
        }
    }
    let mut discovered = discover_save_paths(game, home);
    discovered.extend(extra_save_candidates(game, home));
    for item in discovered {
        let text = item
            .get("path")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let is_shared = item.get("shared").and_then(Value::as_bool).unwrap_or(false)
            || shared_set.contains(&shared_path_key(text));
        if text.is_empty() || is_shared || !seen_raw.insert(text.to_owned()) {
            continue;
        }
        candidates.push((text.to_owned(), false));
    }

    let mut roots: Vec<Value> = Vec::new();
    let mut seen_resolved: HashSet<PathBuf> = HashSet::new();
    for (raw_text, is_shared) in candidates {
        if !include_shared && is_shared {
            continue;
        }
        let raw_path = expand_user_path(&raw_text);
        reject_symlinks(&raw_path)?;
        if !raw_path.exists() {
            continue;
        }
        let resolved =
            fs::canonicalize(&raw_path).map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
        if !seen_resolved.insert(resolved.clone()) {
            continue;
        }
        roots.push(json!({
            "index": roots.len(),
            "path": resolved.to_string_lossy(),
            "is_file": resolved.is_file(),
            "shared": is_shared,
            "source": Value::Object(save_source_for(game, &raw_text)),
        }));
    }
    if roots.is_empty() {
        return Err(ApiError::vault_no_saves(
            "No existing save files were discovered for this game.",
        ));
    }
    Ok(roots)
}

struct CollectedFile {
    root_idx: usize,
    source_path: PathBuf,
    relpath: String,
    archive_rel: String,
    mtime: i64,
    mode: u32,
}

fn collect_root_files(roots: &[Value]) -> Result<Vec<CollectedFile>, ApiError> {
    let mut collected = Vec::new();
    let mut total_bytes: u64 = 0;

    for root_info in roots {
        let root_idx = root_info.get("index").and_then(Value::as_u64).unwrap_or(0) as usize;
        let root_path = PathBuf::from(root_info.get("path").and_then(Value::as_str).unwrap_or(""));
        reject_symlinks(&root_path)?;
        let is_file = root_info
            .get("is_file")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let pairs: Vec<(PathBuf, String)> = if is_file {
            let name = root_path
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("save")
                .to_owned();
            vec![(root_path.clone(), name)]
        } else {
            let mut list = Vec::new();
            let mut stack = vec![root_path.clone()];
            while let Some(dir) = stack.pop() {
                let Ok(rd) = fs::read_dir(&dir) else {
                    continue;
                };
                let mut entries: Vec<PathBuf> = rd.flatten().map(|e| e.path()).collect();
                entries.sort();
                for entry in entries {
                    let meta = fs::symlink_metadata(&entry)
                        .map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
                    if meta.file_type().is_symlink() {
                        return Err(ApiError::vault_path_escape(format!(
                            "Save path contains a symlink: {}",
                            entry.display()
                        )));
                    }
                    if meta.is_dir() {
                        stack.push(entry);
                    } else if meta.is_file() {
                        let rel = entry
                            .strip_prefix(&root_path)
                            .map_err(|e| ApiError::vault_path_escape(e.to_string()))?
                            .to_string_lossy()
                            .replace('\\', "/");
                        validate_relpath(&rel)?;
                        list.push((entry, rel));
                    }
                }
            }
            list.sort_by(|a, b| a.1.cmp(&b.1));
            list
        };

        for (file_path, rel) in pairs {
            let mut opts = OpenOptions::new();
            opts.read(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                opts.custom_flags(crate::saves::libc_o_nofollow());
            }
            let file = opts.open(&file_path).map_err(|e| {
                ApiError::vault_path_escape(format!(
                    "Save file cannot be opened safely: {} ({e})",
                    file_path.display()
                ))
            })?;
            let meta = file
                .metadata()
                .map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
            if !meta.file_type().is_file() {
                return Err(ApiError::vault_path_escape(format!(
                    "Save path is not a regular file: {}",
                    file_path.display()
                )));
            }
            let size = meta.len();
            let mtime = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs() as i64)
                .unwrap_or(0);
            let mode = file_mode_bits(&meta);
            total_bytes = total_bytes.saturating_add(size);
            if collected.len() >= MAX_SNAPSHOT_FILES {
                return Err(ApiError::vault_limit_exceeded(format!(
                    "Save Vault snapshot exceeds {MAX_SNAPSHOT_FILES} files."
                )));
            }
            if total_bytes > MAX_SNAPSHOT_BYTES {
                return Err(ApiError::vault_limit_exceeded(
                    "Save Vault snapshot exceeds the 512 MiB per-snapshot limit.",
                ));
            }
            collected.push(CollectedFile {
                root_idx,
                source_path: file_path,
                archive_rel: format!("roots/{root_idx}/{rel}"),
                relpath: rel,
                mtime,
                mode,
            });
        }
    }

    if collected.is_empty() {
        return Err(ApiError::vault_no_saves(
            "Save directories exist, but contain no regular save files.",
        ));
    }
    Ok(collected)
}

fn write_index_locked(vault_dir: &Path, index: &Value) -> Result<(), ApiError> {
    fs::create_dir_all(vault_dir).map_err(|e| ApiError::internal(e.to_string()))?;
    set_mode(vault_dir, 0o700);
    let payload = json!({
        "format": INDEX_FORMAT,
        "last_auto_at": index.get("last_auto_at").and_then(Value::as_str).unwrap_or(""),
        "snapshots": index.get("snapshots").and_then(Value::as_array).cloned().unwrap_or_default(),
    });
    let text = serde_json::to_string_pretty(&payload)
        .map_err(|e| ApiError::internal(e.to_string()))?
        + "\n";
    atomic_write_text(&vault_dir.join(INDEX_FILE_NAME), &text, 0o600)
        .map_err(|e| ApiError::internal(e.to_string()))?;
    Ok(())
}

fn sort_entries_desc(entries: &mut [Value]) {
    entries.sort_by(|a, b| {
        let ka = (
            a.get("created_at").and_then(Value::as_str).unwrap_or(""),
            a.get("folder").and_then(Value::as_str).unwrap_or(""),
        );
        let kb = (
            b.get("created_at").and_then(Value::as_str).unwrap_or(""),
            b.get("folder").and_then(Value::as_str).unwrap_or(""),
        );
        kb.cmp(&ka)
    });
}

pub fn rebuild_index(data_dir: &Path, last_auto_at: &str) -> Value {
    let vault_dir = vault_dir_for(data_dir);
    // Hold the vault lock for the whole scan. The scan used to run unlocked
    // while `create_snapshot`/`delete_snapshot` were mutating the same tree, so a
    // rebuild could index a snapshot that was mid-write or already deleted.
    let _guard = VAULT_LOCK.lock();
    let mut entries: Vec<Value> = Vec::new();
    if vault_dir.is_dir()
        && let Ok(g_rd) = fs::read_dir(&vault_dir)
    {
        let mut game_dirs: Vec<PathBuf> = g_rd.flatten().map(|e| e.path()).collect();
        game_dirs.sort();
        for game_dir in game_dirs {
            let gname = game_dir.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if gname.starts_with('.')
                || !game_dir.is_dir()
                || game_dir
                    .symlink_metadata()
                    .map(|m| m.file_type().is_symlink())
                    .unwrap_or(true)
            {
                continue;
            }
            let Ok(s_rd) = fs::read_dir(&game_dir) else {
                continue;
            };
            let mut snap_dirs: Vec<PathBuf> = s_rd.flatten().map(|e| e.path()).collect();
            snap_dirs.sort();
            for snap_dir in snap_dirs {
                let sname = snap_dir.file_name().and_then(|s| s.to_str()).unwrap_or("");
                if sname.starts_with('.')
                    || !snap_dir.is_dir()
                    || snap_dir
                        .symlink_metadata()
                        .map(|m| m.file_type().is_symlink())
                        .unwrap_or(true)
                {
                    continue;
                }
                let manifest_path = snap_dir.join(SNAPSHOT_FILE_NAME);
                // A symlinked manifest would let a link inside the vault point the
                // rebuild at a file outside it.
                if manifest_path
                    .symlink_metadata()
                    .map(|m| m.file_type().is_symlink() || !m.file_type().is_file())
                    .unwrap_or(true)
                {
                    continue;
                }
                let Ok(bytes) = fs::read(&manifest_path) else {
                    continue;
                };
                let Ok(raw) = serde_json::from_slice::<Value>(&bytes) else {
                    continue;
                };
                let Some(id) = raw
                    .get("id")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                else {
                    continue;
                };
                let mut h = Sha256::new();
                h.update(&bytes);
                let digest = hex::encode(h.finalize());
                let trigger = raw
                    .get("trigger")
                    .and_then(Value::as_str)
                    .unwrap_or("manual");
                let mut entry = json!({
                    "id": id,
                    "game_id": raw.get("game_id").and_then(Value::as_str).unwrap_or(""),
                    "game_key": gname,
                    "folder": sname,
                    "game_title": raw.get("game_title").and_then(Value::as_str).unwrap_or(""),
                    "created_at": raw.get("created_at").and_then(Value::as_str).unwrap_or(""),
                    "trigger": trigger,
                    "files": raw.get("files").and_then(Value::as_array).map(Vec::len).unwrap_or(0),
                    "bytes": raw.get("bytes").and_then(Value::as_u64).unwrap_or(0),
                    "sha256": digest,
                    "exempt_from_prune": trigger == "pre-restore",
                });
                if let Some(lid) = raw
                    .get("launch_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    && let Some(obj) = entry.as_object_mut()
                {
                    obj.insert("launch_id".into(), Value::String(lid.to_owned()));
                }
                entries.push(entry);
            }
        }
    }
    sort_entries_desc(&mut entries);
    let rebuilt = json!({
        "format": INDEX_FORMAT,
        "last_auto_at": last_auto_at,
        "snapshots": entries,
    });
    let _ = write_index_locked(&vault_dir, &rebuilt);
    rebuilt
}

pub fn load_index(data_dir: &Path) -> Value {
    let vault_dir = vault_dir_for(data_dir);
    let index_path = vault_dir.join(INDEX_FILE_NAME);
    let _guard = VAULT_LOCK.lock();
    if !index_path.is_file() {
        let has_game_dirs = vault_dir.is_dir()
            && fs::read_dir(&vault_dir)
                .ok()
                .into_iter()
                .flatten()
                .flatten()
                .any(|e| {
                    let p = e.path();
                    p.is_dir()
                        && !p
                            .file_name()
                            .and_then(|s| s.to_str())
                            .unwrap_or("")
                            .starts_with('.')
                });
        if has_game_dirs {
            return rebuild_index(data_dir, "");
        }
        return empty_index();
    }
    let Ok(raw_text) = fs::read_to_string(&index_path) else {
        return rebuild_index(data_dir, "");
    };
    let Ok(raw) = serde_json::from_str::<Value>(&raw_text) else {
        return rebuild_index(data_dir, "");
    };
    let Some(snaps) = raw.get("snapshots").and_then(Value::as_array) else {
        return rebuild_index(data_dir, "");
    };
    let valid: Vec<Value> = snaps
        .iter()
        .filter(|s| {
            s.is_object()
                && s.get("id")
                    .and_then(Value::as_str)
                    .is_some_and(|x| !x.is_empty())
        })
        .cloned()
        .collect();
    json!({
        "format": raw.get("format").and_then(Value::as_i64).unwrap_or(INDEX_FORMAT),
        "last_auto_at": raw.get("last_auto_at").and_then(Value::as_str).unwrap_or(""),
        "snapshots": valid,
    })
}

/// Stream `src` into `dest` (opened `O_NOFOLLOW`, hashed) and return the SHA-256
/// hex digest plus the number of bytes actually written.
///
/// `max_bytes` caps the copy: a file that grew between the scan in
/// [`collect_root_files`] and this copy cannot push the snapshot past
/// [`MAX_SNAPSHOT_BYTES`], and the returned byte count (not the stale scanned
/// size) is what callers record in the manifest.
fn copy_with_sha256(src: &Path, dest: &Path, max_bytes: u64) -> Result<(String, u64), ApiError> {
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| ApiError::internal(e.to_string()))?;
        set_mode(parent, 0o700);
    }
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(crate::saves::libc_o_nofollow());
    }
    let mut reader = opts
        .open(src)
        .map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
    let meta = reader
        .metadata()
        .map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
    if !meta.file_type().is_file() {
        return Err(ApiError::vault_path_escape(format!(
            "Save path is not a regular file: {}",
            src.display()
        )));
    }
    let mut out = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(dest)
        .map_err(|e| ApiError::internal(e.to_string()))?;
    set_mode(dest, 0o600);
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    let mut written: u64 = 0;
    loop {
        let n = reader
            .read(&mut buf)
            .map_err(|e| ApiError::internal(e.to_string()))?;
        if n == 0 {
            break;
        }
        written = written.checked_add(n as u64).ok_or_else(|| {
            ApiError::vault_limit_exceeded(
                "Save Vault snapshot exceeds the 512 MiB per-snapshot limit.",
            )
        })?;
        if written > max_bytes {
            return Err(ApiError::vault_limit_exceeded(
                "Save Vault snapshot exceeds the 512 MiB per-snapshot limit.",
            ));
        }
        hasher.update(&buf[..n]);
        out.write_all(&buf[..n])
            .map_err(|e| ApiError::internal(e.to_string()))?;
    }
    out.flush().map_err(|e| ApiError::internal(e.to_string()))?;
    out.sync_all()
        .map_err(|e| ApiError::internal(e.to_string()))?;
    Ok((hex::encode(hasher.finalize()), written))
}

fn prune_game_snapshots_locked(
    vault_dir: &Path,
    index: &mut Value,
    game_key: &str,
    keep: usize,
) -> usize {
    let keep = clamp_keep(Some(keep as i64), DEFAULT_KEEP);
    let all_rows = index
        .get("snapshots")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut prunable: Vec<Value> = all_rows
        .iter()
        .filter(|row| {
            row.get("game_key").and_then(Value::as_str) == Some(game_key)
                && !row
                    .get("exempt_from_prune")
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
                && row.get("trigger").and_then(Value::as_str) != Some("pre-restore")
        })
        .cloned()
        .collect();
    sort_entries_desc(&mut prunable);
    if prunable.len() <= keep {
        return 0;
    }
    let to_drop = &prunable[keep..];
    let drop_ids: HashSet<String> = to_drop
        .iter()
        .filter_map(|r| r.get("id").and_then(Value::as_str).map(str::to_owned))
        .collect();
    for row in to_drop {
        if let Some(folder) = row
            .get("folder")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            && let Ok(snap_dir) = safe_snapshot_dir(vault_dir, game_key, folder)
        {
            let _ = fs::remove_dir_all(&snap_dir);
        }
    }
    let kept: Vec<Value> = all_rows
        .into_iter()
        .filter(|r| {
            r.get("id")
                .and_then(Value::as_str)
                .is_none_or(|id| !drop_ids.contains(id))
        })
        .collect();
    if let Some(obj) = index.as_object_mut() {
        obj.insert("snapshots".into(), Value::Array(kept));
    }
    drop_ids.len()
}

pub fn create_snapshot(
    data_dir: &Path,
    game: &Value,
    trigger: &str,
    include_shared: Option<bool>,
    home: Option<&Path>,
    keep: Option<usize>,
    progress_cb: Option<&mut dyn FnMut(usize, usize)>,
) -> Result<Value, ApiError> {
    create_snapshot_with_options(
        data_dir,
        game,
        CreateSnapshotOptions {
            trigger,
            include_shared,
            home,
            keep,
            launch_id: None,
            cancel_flag: None,
            progress_cb,
        },
    )
}

pub fn create_snapshot_with_options(
    data_dir: &Path,
    game: &Value,
    mut opts: CreateSnapshotOptions<'_, '_>,
) -> Result<Value, ApiError> {
    if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
        return Err(ApiError::new(
            409,
            "JOB_CANCELLED",
            "Save Vault snapshot was cancelled.",
        ));
    }
    let trig = match opts.trigger {
        "manual" | "session_close" | "auto" | "pre-restore" => opts.trigger,
        _ => "manual",
    };
    let inc_shared = opts
        .include_shared
        .unwrap_or(matches!(trig, "manual" | "pre-restore"));
    let clean_launch_id = opts.launch_id.map(str::trim).filter(|s| !s.is_empty());
    let vault_dir = vault_dir_for(data_dir);
    let game_key = game_vault_key(game);
    let snap_id = new_snapshot_id();
    let now = Timestamp::now();
    let created_at = utc_iso(now);

    let _sync_guard = SAVE_SYNC_LOCK.lock();
    let _vault_guard = VAULT_LOCK.lock();

    let roots = resolve_game_save_roots(game, inc_shared, opts.home)?;
    let items = collect_root_files(&roots)?;
    let seq = SNAPSHOT_SEQ.fetch_add(1, Ordering::Relaxed) + 1;
    let suffix = &snap_id[snap_id.len().saturating_sub(4)..];
    let folder_name = format!("{}_{:04}_{}", utc_compact(now), seq, suffix);
    let game_dir = vault_dir.join(&game_key);
    fs::create_dir_all(&game_dir).map_err(|e| ApiError::internal(e.to_string()))?;
    set_mode(&game_dir, 0o700);
    let staging_dir = game_dir.join(format!(".staging-{snap_id}"));
    let final_dir = safe_snapshot_dir(&vault_dir, &game_key, &folder_name)?;

    let res = (|| -> Result<Value, ApiError> {
        fs::create_dir(&staging_dir).map_err(|e| ApiError::internal(e.to_string()))?;
        set_mode(&staging_dir, 0o700);
        let mut manifest_files = Vec::with_capacity(items.len());
        let mut total_bytes: u64 = 0;
        let total_items = items.len();
        for (idx, item) in items.iter().enumerate() {
            if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
                return Err(ApiError::new(
                    409,
                    "JOB_CANCELLED",
                    "Save Vault snapshot was cancelled before commit.",
                ));
            }
            let dest = staging_dir.join(&item.archive_rel);
            let remaining = MAX_SNAPSHOT_BYTES.saturating_sub(total_bytes);
            let (digest, copied) = copy_with_sha256(&item.source_path, &dest, remaining)?;
            // Record what was actually written: the scanned `item.size` predates
            // the copy and goes stale if the save grew or shrank in between.
            total_bytes = total_bytes.saturating_add(copied);
            manifest_files.push(json!({
                "root": item.root_idx,
                "relpath": item.relpath,
                "archive_rel": item.archive_rel,
                "size": copied,
                "mtime": item.mtime,
                "mode": item.mode,
                "sha256": digest,
            }));
            if let Some(cb) = opts.progress_cb.as_deref_mut() {
                cb(idx + 1, total_items);
            }
        }

        if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
            return Err(ApiError::new(
                409,
                "JOB_CANCELLED",
                "Save Vault snapshot was cancelled before commit.",
            ));
        }

        let game_id = game.get("game_id").and_then(Value::as_str).unwrap_or("");
        let game_title = game
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("Untitled");
        let mut manifest = json!({
            "format": SNAPSHOT_FORMAT,
            "id": snap_id,
            "game_id": game_id,
            "game_title": game_title,
            "created_at": created_at,
            "trigger": trig,
            "roots": roots,
            "files": manifest_files,
            "bytes": total_bytes,
        });
        if let Some(lid) = clean_launch_id
            && let Some(obj) = manifest.as_object_mut()
        {
            obj.insert("launch_id".into(), Value::String(lid.to_owned()));
        }
        let manifest_text = serde_json::to_string_pretty(&manifest)
            .map_err(|e| ApiError::internal(e.to_string()))?
            + "\n";
        let mut h = Sha256::new();
        h.update(manifest_text.as_bytes());
        let manifest_sha = hex::encode(h.finalize());
        atomic_write_text(&staging_dir.join(SNAPSHOT_FILE_NAME), &manifest_text, 0o600)
            .map_err(|e| ApiError::internal(e.to_string()))?;
        fsync_directory(&staging_dir);
        if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
            return Err(ApiError::new(
                409,
                "JOB_CANCELLED",
                "Save Vault snapshot was cancelled before commit.",
            ));
        }
        fs::rename(&staging_dir, &final_dir).map_err(|e| ApiError::internal(e.to_string()))?;
        fsync_directory(&game_dir);

        let mut index = load_index(data_dir);
        let mut entry = json!({
            "id": snap_id,
            "game_id": game_id,
            "game_key": game_key,
            "folder": folder_name,
            "game_title": game_title,
            "created_at": created_at,
            "trigger": trig,
            "files": manifest_files.len(),
            "bytes": total_bytes,
            "sha256": manifest_sha,
            "exempt_from_prune": trig == "pre-restore",
        });
        if let Some(lid) = clean_launch_id
            && let Some(obj) = entry.as_object_mut()
        {
            obj.insert("launch_id".into(), Value::String(lid.to_owned()));
        }
        let mut snaps = vec![entry.clone()];
        if let Some(existing) = index.get("snapshots").and_then(Value::as_array) {
            for row in existing {
                if row.get("id").and_then(Value::as_str) != Some(snap_id.as_str()) {
                    snaps.push(row.clone());
                }
            }
        }
        if let Some(obj) = index.as_object_mut() {
            obj.insert("snapshots".into(), Value::Array(snaps));
        }
        let pruned = if let Some(k) = opts.keep
            && trig != "pre-restore"
        {
            prune_game_snapshots_locked(&vault_dir, &mut index, &game_key, k)
        } else {
            0
        };
        write_index_locked(&vault_dir, &index)?;
        let mut result = json!({
            "snapshot_id": snap_id,
            "game_id": game_id,
            "game_key": game_key,
            "created_at": created_at,
            "trigger": trig,
            "files": manifest_files.len(),
            "bytes": total_bytes,
            "pruned": pruned,
            "snapshot": entry,
        });
        if let Some(lid) = clean_launch_id
            && let Some(obj) = result.as_object_mut()
        {
            obj.insert("launch_id".into(), Value::String(lid.to_owned()));
        }
        Ok(result)
    })();
    if staging_dir.exists() {
        let _ = fs::remove_dir_all(&staging_dir);
    }
    res
}

pub fn list_snapshots(data_dir: &Path, game_id: &str) -> Vec<Value> {
    list_snapshots_filtered(data_dir, game_id, None)
}

/// List snapshots optionally filtered by `game_id` and/or exact `launch_id`.
/// When `launch_id` is supplied, requires BOTH non-empty `game_id` and exact `launch_id` match
/// (a manual, pruned, or older snapshot without that link is never a match).
pub fn list_snapshots_filtered(
    data_dir: &Path,
    game_id: &str,
    launch_id: Option<&str>,
) -> Vec<Value> {
    let index = load_index(data_dir);
    let mut rows = index
        .get("snapshots")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let wanted_game = game_id.trim();
    if let Some(lid) = launch_id.map(str::trim).filter(|s| !s.is_empty()) {
        if wanted_game.is_empty() {
            return Vec::new();
        }
        rows.retain(|r| {
            r.get("game_id").and_then(Value::as_str) == Some(wanted_game)
                && r.get("launch_id").and_then(Value::as_str) == Some(lid)
        });
    } else if !wanted_game.is_empty() {
        rows.retain(|r| r.get("game_id").and_then(Value::as_str) == Some(wanted_game));
    }
    sort_entries_desc(&mut rows);
    rows
}

/// Strictly join a Moment/session to a Vault snapshot by BOTH stable `game_id` AND `launch_id`.
/// A manual, pruned, or older snapshot without that exact link never matches.
pub fn find_snapshot_for_launch(data_dir: &Path, game_id: &str, launch_id: &str) -> Option<Value> {
    let gid = game_id.trim();
    let lid = launch_id.trim();
    if gid.is_empty() || lid.is_empty() {
        return None;
    }
    list_snapshots_filtered(data_dir, gid, Some(lid))
        .into_iter()
        .next()
}

pub fn vault_summary_readonly(data_dir: &Path) -> Value {
    let index_path = vault_dir_for(data_dir).join(INDEX_FILE_NAME);
    let Ok(raw_text) = fs::read_to_string(&index_path) else {
        return json!({"snapshots": 0, "bytes": 0, "games": 0});
    };
    let Ok(raw) = serde_json::from_str::<Value>(&raw_text) else {
        return json!({"snapshots": 0, "bytes": 0, "games": 0});
    };
    let Some(rows) = raw.get("snapshots").and_then(Value::as_array) else {
        return json!({"snapshots": 0, "bytes": 0, "games": 0});
    };
    let mut count = 0usize;
    let mut bytes = 0u64;
    let mut games: HashSet<String> = HashSet::new();
    for row in rows {
        if row
            .get("id")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty())
        {
            count += 1;
            bytes = bytes.saturating_add(row.get("bytes").and_then(Value::as_u64).unwrap_or(0));
            if let Some(gk) = row.get("game_key").and_then(Value::as_str)
                && !gk.is_empty()
            {
                games.insert(gk.to_owned());
            }
        }
    }
    json!({
        "snapshots": count,
        "bytes": bytes,
        "games": games.len(),
    })
}

pub fn vault_status(data_dir: &Path, game_id: &str, settings: Option<&Value>) -> Value {
    let rows = list_snapshots(data_dir, "");
    let total_bytes: u64 = rows
        .iter()
        .map(|r| r.get("bytes").and_then(Value::as_u64).unwrap_or(0))
        .sum();
    let games_count: HashSet<&str> = rows
        .iter()
        .filter_map(|r| r.get("game_key").and_then(Value::as_str))
        .filter(|s| !s.is_empty())
        .collect();
    let wanted = game_id.trim();
    let game_rows: Vec<&Value> = if !wanted.is_empty() {
        rows.iter()
            .filter(|r| r.get("game_id").and_then(Value::as_str) == Some(wanted))
            .collect()
    } else {
        Vec::new()
    };
    let game_bytes: u64 = game_rows
        .iter()
        .map(|r| r.get("bytes").and_then(Value::as_u64).unwrap_or(0))
        .sum();
    let cfg = settings.and_then(Value::as_object);
    let enabled = cfg
        .and_then(|c| c.get("save_vault_enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let keep = clamp_keep(
        cfg.and_then(|c| c.get("save_vault_keep"))
            .and_then(Value::as_i64),
        DEFAULT_KEEP,
    );
    let on_close = cfg
        .and_then(|c| c.get("save_vault_on_close"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let auto_days = cfg
        .and_then(|c| c.get("save_vault_auto_days"))
        .and_then(Value::as_i64)
        .unwrap_or(0);

    json!({
        "snapshots": rows.len(),
        "bytes": total_bytes,
        "games": games_count.len(),
        "over_5gb_warning": total_bytes >= SIZE_WARNING_BYTES,
        "warning_threshold_bytes": SIZE_WARNING_BYTES,
        "game_snapshots": game_rows.len(),
        "game_bytes": game_bytes,
        "settings": {
            "save_vault_enabled": enabled,
            "save_vault_keep": keep,
            "save_vault_on_close": on_close,
            "save_vault_auto_days": auto_days,
        },
    })
}

fn locate_snapshot(
    data_dir: &Path,
    game: Option<&Value>,
    snapshot_id: &str,
) -> Result<(Value, PathBuf, Value), ApiError> {
    let vault_dir = vault_dir_for(data_dir);
    let index = load_index(data_dir);
    let entry = index
        .get("snapshots")
        .and_then(Value::as_array)
        .and_then(|arr| {
            arr.iter()
                .find(|r| r.get("id").and_then(Value::as_str) == Some(snapshot_id))
        })
        .cloned()
        .ok_or_else(|| {
            ApiError::vault_snapshot_missing(format!(
                "Save Vault snapshot not found: {snapshot_id}"
            ))
        })?;
    if let Some(g) = game {
        let gid = g
            .get("game_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        if !gid.is_empty() && entry.get("game_id").and_then(Value::as_str).unwrap_or("") != gid {
            return Err(ApiError::vault_game_mismatch(
                "Save Vault snapshot belongs to a different game.",
            ));
        }
    }
    let game_key = entry.get("game_key").and_then(Value::as_str).unwrap_or("");
    let folder = entry.get("folder").and_then(Value::as_str).unwrap_or("");
    let snap_dir = safe_snapshot_dir(&vault_dir, game_key, folder)?;
    let manifest_path = snap_dir.join(SNAPSHOT_FILE_NAME);
    if !manifest_path.is_file() {
        return Err(ApiError::vault_snapshot_missing(format!(
            "Snapshot manifest missing on disk: {snapshot_id}"
        )));
    }
    let raw = fs::read_to_string(&manifest_path).map_err(|_| {
        ApiError::vault_snapshot_missing(format!("Snapshot manifest unreadable: {snapshot_id}"))
    })?;
    let manifest: Value = serde_json::from_str(&raw).map_err(|_| {
        ApiError::vault_snapshot_missing(format!("Snapshot manifest unreadable: {snapshot_id}"))
    })?;
    Ok((entry, snap_dir, manifest))
}

/// Strip Windows extended-length verbatim disk prefixes (`\\?\C:\...`) and apply
/// platform path folding so `fs::canonicalize` paths stored in older snapshots
/// match `resolve_non_strict` paths on Windows (NEW-RC-01).
fn normalized_save_root_key(path: &Path) -> String {
    // Manifest roots are stored canonicalized, which on Windows expands
    // 8.3 short names (RUNNER~1 -> runneradmin) and adds the verbatim
    // prefix, while configured save_paths keep the short form. Canonicalize
    // here too so both sides of the comparison name the same directory.
    let canonical = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let raw = canonical.to_string_lossy();
    let stripped = if cfg!(windows) {
        if let Some(rest) = raw.strip_prefix(r"\\?\UNC\") {
            format!(r"\\{rest}")
        } else if let Some(rest) = raw.strip_prefix(r"\\?\") {
            rest.to_owned()
        } else {
            raw.into_owned()
        }
    } else {
        raw.into_owned()
    };
    path_identity_fold(&stripped)
}

fn current_allowed_save_roots(
    game: &Value,
    home: Option<&Path>,
) -> Result<HashSet<String>, ApiError> {
    let mut allowed = HashSet::new();
    if let Some(configured) = game.get("save_paths").and_then(Value::as_array) {
        for raw in configured {
            if let Some(text) = raw.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                let expanded = expand_user_path(text);
                reject_symlinks(&expanded)?;
                allowed.insert(normalized_save_root_key(&resolve_non_strict(&expanded)));
            }
        }
    }
    let mut discovered = discover_save_paths(game, home);
    discovered.extend(extra_save_candidates(game, home));
    for item in discovered {
        if let Some(text) = item
            .get("path")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            let expanded = expand_user_path(text);
            if reject_symlinks(&expanded).is_ok() {
                allowed.insert(normalized_save_root_key(&resolve_non_strict(&expanded)));
            }
        }
    }
    Ok(allowed)
}

fn verify_manifest_roots_match_game(
    game: &Value,
    manifest: &Value,
    home: Option<&Path>,
) -> Result<(), ApiError> {
    let allowed = current_allowed_save_roots(game, home)?;
    let Some(m_roots) = manifest.get("roots").and_then(Value::as_array) else {
        return Err(ApiError::vault_path_escape(
            "Snapshot manifest has no save roots.",
        ));
    };
    if m_roots.is_empty() {
        return Err(ApiError::vault_path_escape(
            "Snapshot manifest has no save roots.",
        ));
    }
    for r in m_roots {
        let raw_str = r.get("path").and_then(Value::as_str).unwrap_or("").trim();
        if raw_str.is_empty() {
            return Err(ApiError::vault_path_escape(
                "Snapshot contains an empty save root.",
            ));
        }
        let raw_path = expand_user_path(raw_str);
        reject_symlinks(&raw_path)?;
        let resolved = normalized_save_root_key(&resolve_non_strict(&raw_path));
        if !allowed.contains(&resolved) {
            return Err(ApiError::vault_path_escape(
                "Snapshot save root no longer matches this game's current save locations.",
            ));
        }
    }
    Ok(())
}

fn verify_snapshot_on_disk(
    data_dir: &Path,
    game: &Value,
    snapshot_id: &str,
) -> Result<(), ApiError> {
    let (_entry, snap_dir, manifest) = locate_snapshot(data_dir, Some(game), snapshot_id)?;
    let snap_dir_res = resolve_non_strict(&snap_dir);
    let Some(files) = manifest.get("files").and_then(Value::as_array) else {
        return Err(ApiError::vault_safety_snapshot_failed(
            "Safety snapshot manifest is missing file entries.",
        ));
    };
    for item in files {
        let archive_rel = item
            .get("archive_rel")
            .and_then(Value::as_str)
            .unwrap_or("");
        validate_relpath(archive_rel)?;
        let src = resolve_non_strict(&snap_dir.join(archive_rel));
        if !src.starts_with(&snap_dir_res) {
            return Err(ApiError::vault_safety_snapshot_failed(
                "Safety snapshot path escaped vault directory.",
            ));
        }
        let meta = fs::symlink_metadata(&src).map_err(|_| {
            ApiError::vault_safety_snapshot_failed("Safety snapshot file is missing on disk.")
        })?;
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Err(ApiError::vault_safety_snapshot_failed(
                "Safety snapshot file is not a regular file.",
            ));
        }
        if let Some(expected_sha) = item.get("sha256").and_then(Value::as_str) {
            let actual_sha = file_sha256(&src).map_err(|_| {
                ApiError::vault_safety_snapshot_failed(
                    "Safety snapshot file could not be verified.",
                )
            })?;
            if actual_sha != expected_sha {
                return Err(ApiError::vault_safety_snapshot_failed(
                    "Safety snapshot file checksum verification failed.",
                ));
            }
        }
    }
    Ok(())
}

pub fn diff_snapshot(data_dir: &Path, game: &Value, snapshot_id: &str) -> Result<Value, ApiError> {
    diff_snapshot_with_options(data_dir, game, snapshot_id, false, None)
}

pub fn diff_snapshot_with_options(
    data_dir: &Path,
    game: &Value,
    snapshot_id: &str,
    include_removals: bool,
    home: Option<&Path>,
) -> Result<Value, ApiError> {
    diff_snapshot_inner(
        data_dir,
        game,
        snapshot_id,
        include_removals,
        home,
        Some(PREVIEW_BUCKET_LIMIT),
    )
}

fn diff_snapshot_inner(
    data_dir: &Path,
    game: &Value,
    snapshot_id: &str,
    include_removals: bool,
    home: Option<&Path>,
    preview_limit: Option<usize>,
) -> Result<Value, ApiError> {
    let (_entry, _snap_dir, manifest) = locate_snapshot(data_dir, Some(game), snapshot_id)?;
    verify_manifest_roots_match_game(game, &manifest, home)?;
    let mut roots: HashMap<i64, &Value> = HashMap::new();
    if let Some(arr) = manifest.get("roots").and_then(Value::as_array) {
        for r in arr {
            if let Some(idx) = r.get("index").and_then(Value::as_i64) {
                roots.insert(idx, r);
            }
        }
    }

    let mut added = Vec::new();
    let mut changed = Vec::new();
    let mut unchanged = Vec::new();
    let mut removed = Vec::new();
    let mut expected_targets: HashSet<PathBuf> = HashSet::new();
    let mut digest_rows: Vec<String> = Vec::new();

    if let Some(files) = manifest.get("files").and_then(Value::as_array) {
        for item in files {
            let root_idx = item.get("root").and_then(Value::as_i64).unwrap_or(0);
            let Some(root_info) = roots.get(&root_idx) else {
                continue;
            };
            let root_path =
                PathBuf::from(root_info.get("path").and_then(Value::as_str).unwrap_or(""));
            let relpath = item.get("relpath").and_then(Value::as_str).unwrap_or("");
            let is_file = root_info
                .get("is_file")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let target = resolve_contained_target(&root_path, relpath, is_file)?;
            expected_targets.insert(target.clone());
            let snap_sha = item.get("sha256").and_then(Value::as_str).unwrap_or("");
            let row_info = json!({
                "path": target.to_string_lossy(),
                "relpath": relpath,
                "size": item.get("size").and_then(Value::as_u64).unwrap_or(0),
            });
            if !target.is_file() {
                if !target.exists() {
                    added.push(row_info);
                    digest_rows.push(format!("A|{root_idx}|{relpath}|{snap_sha}|missing"));
                    continue;
                }
                // The live path exists but is not a regular file (a directory
                // squatting on the save name, say): `file_sha256` errors on that,
                // which used to fail the whole preview. Report the collision as
                // a change instead.
                changed.push(row_info);
                digest_rows.push(format!("C|{root_idx}|{relpath}|{snap_sha}|not-a-file"));
                continue;
            }
            let live_hash =
                file_sha256(&target).map_err(|e| ApiError::vault_path_escape(e.to_string()))?;
            if item.get("sha256").and_then(Value::as_str) == Some(live_hash.as_str()) {
                unchanged.push(row_info);
                digest_rows.push(format!("U|{root_idx}|{relpath}|{snap_sha}|{live_hash}"));
            } else {
                changed.push(row_info);
                digest_rows.push(format!("C|{root_idx}|{relpath}|{snap_sha}|{live_hash}"));
            }
        }
    }

    for (root_idx, root_info) in &roots {
        let root_path = PathBuf::from(root_info.get("path").and_then(Value::as_str).unwrap_or(""));
        if !root_path.exists() {
            continue;
        }
        reject_symlinks(&root_path)?;
        if root_info
            .get("is_file")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            let res = resolve_non_strict(&root_path);
            if !expected_targets.contains(&res) && root_path.is_file() {
                let sz = fs::metadata(&root_path).map(|m| m.len()).unwrap_or(0);
                let live_hash = file_sha256(&root_path).unwrap_or_default();
                let rel = root_path.file_name().and_then(|s| s.to_str()).unwrap_or("");
                removed.push(json!({
                    "path": root_path.to_string_lossy(),
                    "relpath": rel,
                    "size": sz,
                }));
                digest_rows.push(format!("R|{root_idx}|{rel}|{sz}|{live_hash}"));
            }
        } else {
            let mut stack = vec![root_path.clone()];
            let mut live_files = Vec::new();
            while let Some(dir) = stack.pop() {
                let Ok(rd) = fs::read_dir(&dir) else {
                    continue;
                };
                for e in rd.flatten() {
                    let p = e.path();
                    let meta = fs::symlink_metadata(&p)
                        .map_err(|err| ApiError::vault_path_escape(err.to_string()))?;
                    if meta.file_type().is_symlink() {
                        return Err(ApiError::vault_path_escape(format!(
                            "Live save directory contains symlink: {}",
                            p.display()
                        )));
                    }
                    if meta.is_dir() {
                        stack.push(p);
                    } else if meta.is_file() {
                        live_files.push((p, meta.len()));
                    }
                }
            }
            live_files.sort_by(|a, b| a.0.cmp(&b.0));
            for (live, sz) in live_files {
                let res = resolve_non_strict(&live);
                if !expected_targets.contains(&res) {
                    let rel = live
                        .strip_prefix(&root_path)
                        .ok()
                        .map(|p| p.to_string_lossy().replace('\\', "/"))
                        .unwrap_or_default();
                    let live_hash = file_sha256(&live).unwrap_or_default();
                    removed.push(json!({
                        "path": live.to_string_lossy(),
                        "relpath": rel,
                        "size": sz,
                    }));
                    digest_rows.push(format!("R|{root_idx}|{rel}|{sz}|{live_hash}"));
                }
            }
        }
    }

    digest_rows.sort();
    let mut hasher = Sha256::new();
    hasher.update(snapshot_id.as_bytes());
    hasher.update(if include_removals {
        b"|rem=1|"
    } else {
        b"|rem=0|"
    });
    for row in &digest_rows {
        hasher.update(row.as_bytes());
        hasher.update(b"\n");
    }
    let preview_digest = hex::encode(hasher.finalize());
    let would_change =
        !added.is_empty() || !changed.is_empty() || (include_removals && !removed.is_empty());

    Ok(json!({
        "snapshot_id": snapshot_id,
        "preview_digest": preview_digest,
        "would_change": would_change,
        "counts": {
            "added": added.len(),
            "changed": changed.len(),
            "removed": removed.len(),
            "unchanged": unchanged.len(),
        },
        "added": &added[..added.len().min(preview_limit.unwrap_or(usize::MAX))],
        "changed": &changed[..changed.len().min(preview_limit.unwrap_or(usize::MAX))],
        "removed": &removed[..removed.len().min(preview_limit.unwrap_or(usize::MAX))],
        "unchanged": &unchanged[..unchanged.len().min(preview_limit.unwrap_or(usize::MAX))],
    }))
}

fn any_live_files(roots: &HashMap<i64, &Value>) -> bool {
    for root_info in roots.values() {
        let root_path = PathBuf::from(root_info.get("path").and_then(Value::as_str).unwrap_or(""));
        if !root_path.exists() {
            continue;
        }
        if root_info
            .get("is_file")
            .and_then(Value::as_bool)
            .unwrap_or(false)
            && root_path.is_file()
        {
            return true;
        }
        if root_path.is_dir() {
            let mut stack = vec![root_path];
            while let Some(dir) = stack.pop() {
                if let Ok(rd) = fs::read_dir(&dir) {
                    for e in rd.flatten() {
                        let p = e.path();
                        if p.is_file() {
                            return true;
                        }
                        if p.is_dir() {
                            stack.push(p);
                        }
                    }
                }
            }
        }
    }
    false
}

pub fn restore_snapshot(
    data_dir: &Path,
    game: &Value,
    snapshot_id: &str,
    dry_run: bool,
    skip_safety: bool,
    include_removals: bool,
    progress_cb: Option<&mut dyn FnMut(usize, usize)>,
) -> Result<Value, ApiError> {
    restore_snapshot_with_options(
        data_dir,
        game,
        snapshot_id,
        RestoreSnapshotOptions {
            dry_run,
            skip_safety,
            include_removals,
            expected_preview_digest: None,
            home: None,
            cancel_flag: None,
            progress_cb,
        },
    )
}

pub fn restore_snapshot_with_options(
    data_dir: &Path,
    game: &Value,
    snapshot_id: &str,
    mut opts: RestoreSnapshotOptions<'_, '_>,
) -> Result<Value, ApiError> {
    let _sync_guard = SAVE_SYNC_LOCK.lock();
    let _vault_guard = VAULT_LOCK.lock();

    let (_entry, snap_dir, manifest) = locate_snapshot(data_dir, Some(game), snapshot_id)?;
    verify_manifest_roots_match_game(game, &manifest, opts.home)?;
    let mut roots: HashMap<i64, &Value> = HashMap::new();
    if let Some(arr) = manifest.get("roots").and_then(Value::as_array) {
        for r in arr {
            if let Some(idx) = r.get("index").and_then(Value::as_i64) {
                roots.insert(idx, r);
            }
        }
    }

    let snap_dir_res = resolve_non_strict(&snap_dir);
    let mut planned: Vec<(&Value, PathBuf, PathBuf, String)> = Vec::new();
    if let Some(files) = manifest.get("files").and_then(Value::as_array) {
        for item in files {
            let root_idx = item.get("root").and_then(Value::as_i64).unwrap_or(0);
            let Some(root_info) = roots.get(&root_idx) else {
                return Err(ApiError::vault_path_escape(format!(
                    "Snapshot references unknown root index: {root_idx}"
                )));
            };
            let root_path =
                PathBuf::from(root_info.get("path").and_then(Value::as_str).unwrap_or(""));
            let relpath = item.get("relpath").and_then(Value::as_str).unwrap_or("");
            let is_file = root_info
                .get("is_file")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let dest = resolve_contained_target(&root_path, relpath, is_file)?;
            let archive_rel = item
                .get("archive_rel")
                .and_then(Value::as_str)
                .unwrap_or("");
            validate_relpath(archive_rel)?;
            let src = resolve_non_strict(&snap_dir.join(archive_rel));
            if !src.starts_with(&snap_dir_res) {
                return Err(ApiError::vault_path_escape(format!(
                    "Snapshot source path escapes vault: {archive_rel}"
                )));
            }
            planned.push((item, src, dest, relpath.to_owned()));
        }
    }

    let diff = diff_snapshot_inner(
        data_dir,
        game,
        snapshot_id,
        opts.include_removals,
        opts.home,
        None,
    )?;
    let preview_digest = diff
        .get("preview_digest")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let would_change = diff
        .get("would_change")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if opts.dry_run {
        let unch = diff
            .get("counts")
            .and_then(|c| c.get("unchanged"))
            .and_then(Value::as_u64)
            .unwrap_or(0);
        return Ok(json!({
            "snapshot_id": snapshot_id,
            "safety_snapshot_id": Value::Null,
            "dry_run": true,
            "preview_digest": preview_digest,
            "would_change": would_change,
            "diff": diff,
            "files": [],
            "counts": {"restored": 0, "unchanged": unch, "removed": 0, "error": 0},
        }));
    }

    if let Some(expected) = opts
        .expected_preview_digest
        .map(str::trim)
        .filter(|s| !s.is_empty())
        && expected != preview_digest
    {
        return Err(ApiError::preview_stale(
            "Live saves changed since preview. Review the updated diff before restoring.",
        ));
    }

    if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
        return Err(ApiError::new(
            409,
            "JOB_CANCELLED",
            "Restore was cancelled before modifying any live files.",
        ));
    }

    // Precheck ALL snapshot source files and SHA-256 hashes BEFORE replacing ANY live file.
    let mut precheck_errors: Vec<Value> = Vec::new();
    let mut verified_planned: Vec<(&Value, PathBuf, PathBuf, String, String)> =
        Vec::with_capacity(planned.len());
    for (item, src, dest, relpath) in &planned {
        let is_sym = src
            .symlink_metadata()
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(true);
        if !src.is_file() || is_sym {
            precheck_errors.push(json!({
                "path": dest.to_string_lossy(),
                "relpath": relpath,
                "status": "error",
                "error": "Snapshot file missing or invalid.",
            }));
            continue;
        }
        match file_sha256(src) {
            Ok(src_sha) => {
                if item.get("sha256").and_then(Value::as_str) != Some(src_sha.as_str()) {
                    precheck_errors.push(json!({
                        "path": dest.to_string_lossy(),
                        "relpath": relpath,
                        "status": "error",
                        "error": "Snapshot file checksum mismatch.",
                    }));
                } else {
                    verified_planned.push((
                        *item,
                        src.clone(),
                        dest.clone(),
                        relpath.clone(),
                        src_sha,
                    ));
                }
            }
            Err(e) => {
                precheck_errors.push(json!({
                    "path": dest.to_string_lossy(),
                    "relpath": relpath,
                    "status": "error",
                    "error": e.to_string(),
                }));
            }
        }
    }

    if !precheck_errors.is_empty() {
        let failure_sample: Vec<Value> = precheck_errors
            .iter()
            .take(FAILURE_SAMPLE_LIMIT)
            .cloned()
            .collect();
        let error_cnt = precheck_errors.len();
        return Ok(json!({
            "snapshot_id": snapshot_id,
            "safety_snapshot_id": Value::Null,
            "dry_run": false,
            "precheck_failed": true,
            "partial_failure": false,
            "cancelled": false,
            "files": precheck_errors,
            "failure_sample": failure_sample,
            "counts": {
                "restored": 0,
                "unchanged": 0,
                "removed": 0,
                "error": error_cnt,
            },
        }));
    }

    // Verified mandatory safety snapshot before touching any live file when live files would change.
    let mut safety_snapshot_id: Option<String> = None;
    if !opts.skip_safety && would_change && any_live_files(&roots) {
        match create_snapshot_with_options(
            data_dir,
            game,
            CreateSnapshotOptions {
                trigger: "pre-restore",
                include_shared: Some(true),
                home: opts.home,
                keep: None,
                launch_id: None,
                cancel_flag: opts.cancel_flag,
                progress_cb: None,
            },
        ) {
            Ok(safety) => {
                let sid = safety
                    .get("snapshot_id")
                    .and_then(Value::as_str)
                    .map(str::to_owned)
                    .ok_or_else(|| {
                        ApiError::vault_safety_snapshot_failed(
                            "Pre-restore safety snapshot returned no snapshot ID; live saves were left untouched.",
                        )
                    })?;
                verify_snapshot_on_disk(data_dir, game, &sid)?;
                safety_snapshot_id = Some(sid);
            }
            Err(err) if err.code == "NO_SAVES" || err.code == "VAULT_NO_SAVES" => {
                safety_snapshot_id = None;
            }
            Err(err) => {
                return Err(ApiError::vault_safety_snapshot_failed(format!(
                    "Pre-restore safety snapshot failed; live saves were left untouched: {}",
                    err.message
                )));
            }
        }
    }

    let mut results = Vec::new();
    let mut failure_sample = Vec::new();
    let mut restored_cnt = 0usize;
    let mut unchanged_cnt = 0usize;
    let mut removed_cnt = 0usize;
    let mut error_cnt = 0usize;
    let mut cancelled = false;
    let total = verified_planned.len();

    for (idx, (item, src, dest, relpath, src_sha)) in verified_planned.iter().enumerate() {
        if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
            cancelled = true;
            break;
        }
        if let Some(cb) = opts.progress_cb.as_deref_mut() {
            cb(idx + 1, total);
        }
        let res = (|| -> Result<bool, String> {
            let dest_is_sym = dest
                .symlink_metadata()
                .map(|m| m.file_type().is_symlink())
                .unwrap_or(false);
            if dest_is_sym {
                return Err("Destination path is a symlink.".to_owned());
            }
            if dest.exists()
                && dest.is_file()
                && file_sha256(dest).ok().as_deref() == Some(src_sha.as_str())
            {
                return Ok(false);
            }
            let parent = dest
                .parent()
                .ok_or_else(|| "Destination has no parent directory.".to_owned())?;
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            let tmp = tempfile::Builder::new()
                .prefix(".vault-restore-")
                .suffix(".tmp")
                .tempfile_in(parent)
                .map_err(|e| e.to_string())?;
            let tmp_path = tmp.into_temp_path();
            let tmp_buf = tmp_path.to_path_buf();
            let kept = tmp_path.keep().map_err(|e| e.to_string())?;
            let copy_res = copy_with_sha256(src, &kept, MAX_SNAPSHOT_BYTES).map_err(|e| e.message);
            if let Err(e) = copy_res {
                let _ = fs::remove_file(&kept);
                return Err(e);
            }
            let raw_mode = item
                .get("mode")
                .and_then(Value::as_u64)
                .map(|m| (m as u32) & 0o777)
                .unwrap_or(0o600);
            set_mode(&kept, if raw_mode == 0 { 0o600 } else { raw_mode });
            if let Err(e) = fs::rename(&kept, dest) {
                let _ = fs::remove_file(&tmp_buf);
                return Err(e.to_string());
            }
            fsync_directory(parent);
            Ok(true)
        })();
        match res {
            Ok(true) => {
                restored_cnt += 1;
                results.push(json!({"path": dest.to_string_lossy(), "relpath": relpath, "status": "restored"}));
            }
            Ok(false) => {
                unchanged_cnt += 1;
                results.push(json!({"path": dest.to_string_lossy(), "relpath": relpath, "status": "unchanged"}));
            }
            Err(err) => {
                error_cnt += 1;
                let row = json!({"path": dest.to_string_lossy(), "relpath": relpath, "status": "error", "error": err});
                if failure_sample.len() < FAILURE_SAMPLE_LIMIT {
                    failure_sample.push(row.clone());
                }
                results.push(row);
            }
        }
    }

    if !cancelled
        && opts.include_removals
        && let Some(rem) = diff.get("removed").and_then(Value::as_array)
    {
        for item in rem {
            if opts.cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
                cancelled = true;
                break;
            }
            let p = PathBuf::from(item.get("path").and_then(Value::as_str).unwrap_or(""));
            let relpath = item.get("relpath").and_then(Value::as_str).unwrap_or("");
            let is_sym = p
                .symlink_metadata()
                .map(|m| m.file_type().is_symlink())
                .unwrap_or(false);
            if p.is_file() && !is_sym && user_symlink_component(&p).is_none() {
                match fs::remove_file(&p) {
                    Ok(()) => {
                        if let Some(parent) = p.parent() {
                            fsync_directory(parent);
                        }
                        removed_cnt += 1;
                        results.push(json!({"path": p.to_string_lossy(), "relpath": relpath, "status": "removed"}));
                    }
                    Err(e) => {
                        error_cnt += 1;
                        let row = json!({"path": p.to_string_lossy(), "relpath": relpath, "status": "error", "error": e.to_string()});
                        if failure_sample.len() < FAILURE_SAMPLE_LIMIT {
                            failure_sample.push(row.clone());
                        }
                        results.push(row);
                    }
                }
            }
        }
    }

    let partial_failure = error_cnt > 0 && (restored_cnt > 0 || removed_cnt > 0);
    Ok(json!({
        "snapshot_id": snapshot_id,
        "safety_snapshot_id": safety_snapshot_id,
        "dry_run": false,
        "precheck_failed": false,
        "partial_failure": partial_failure,
        "cancelled": cancelled,
        "files": results,
        "failure_sample": failure_sample,
        "counts": {
            "restored": restored_cnt,
            "unchanged": unchanged_cnt,
            "removed": removed_cnt,
            "error": error_cnt,
        },
    }))
}

pub fn delete_snapshot(
    data_dir: &Path,
    game: Option<&Value>,
    snapshot_id: &str,
) -> Result<Value, ApiError> {
    let vault_dir = vault_dir_for(data_dir);
    let _guard = VAULT_LOCK.lock();
    let (entry, snap_dir, _manifest) = locate_snapshot(data_dir, game, snapshot_id)?;
    fs::remove_dir_all(&snap_dir).map_err(|e| ApiError::internal(e.to_string()))?;
    let mut index = load_index(data_dir);
    if let Some(snaps) = index.get_mut("snapshots").and_then(Value::as_array_mut) {
        snaps.retain(|r| r.get("id").and_then(Value::as_str) != Some(snapshot_id));
    }
    write_index_locked(&vault_dir, &index)?;
    Ok(json!({
        "deleted": true,
        "snapshot_id": snapshot_id,
        "game_id": entry.get("game_id").and_then(Value::as_str).unwrap_or(""),
    }))
}

pub fn auto_vault_due(data_dir: &Path, settings: &Value) -> bool {
    let Some(cfg) = settings.as_object() else {
        return false;
    };
    if !cfg
        .get("save_management_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
        || !cfg
            .get("save_vault_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(true)
    {
        return false;
    }
    let auto_days = cfg
        .get("save_vault_auto_days")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if auto_days <= 0 {
        return false;
    }
    let index = load_index(data_dir);
    let raw = index
        .get("last_auto_at")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if raw.is_empty() {
        return true;
    }
    let Ok(last) = raw.parse::<Timestamp>() else {
        return true;
    };
    let elapsed = Timestamp::now().as_second() - last.as_second();
    elapsed >= auto_days * 86400
}

pub fn run_auto_vault_pass(
    data_dir: &Path,
    state: &Value,
    cancel_flag: Option<&AtomicBool>,
) -> Value {
    run_auto_vault_pass_with_registry(data_dir, state, cancel_flag, None)
}

pub fn run_auto_vault_pass_with_registry(
    data_dir: &Path,
    state: &Value,
    cancel_flag: Option<&AtomicBool>,
    registry: Option<&Arc<ProcessRegistry>>,
) -> Value {
    let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
    let keep = clamp_keep(
        settings.get("save_vault_keep").and_then(Value::as_i64),
        DEFAULT_KEEP,
    );
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let mut snapshotted = 0usize;
    let mut skipped = 0usize;
    let mut errors: Vec<String> = Vec::new();
    let mut cancelled = false;

    for game in games {
        if cancel_flag.is_some_and(|c| c.load(Ordering::Acquire)) {
            cancelled = true;
            break;
        }
        if !game.is_object() || game.get("hidden").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        let gid = game
            .get("game_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        let _guard = if let Some(reg) = registry
            && !gid.is_empty()
        {
            match reg.try_reserve_save_op(
                gid,
                "scheduled_vault",
                "",
                "Scheduled Save Vault snapshot",
                true,
                None,
            ) {
                Ok(g) => Some(g),
                Err(_) => {
                    skipped += 1;
                    continue;
                }
            }
        } else {
            None
        };
        match create_snapshot_with_options(
            data_dir,
            game,
            CreateSnapshotOptions {
                trigger: "auto",
                include_shared: Some(false),
                home: None,
                keep: Some(keep),
                launch_id: None,
                cancel_flag,
                progress_cb: None,
            },
        ) {
            Ok(_) => snapshotted += 1,
            Err(err) if err.code == "NO_SAVES" || err.code == "VAULT_NO_SAVES" => skipped += 1,
            Err(err) if err.code == "JOB_CANCELLED" => {
                cancelled = true;
                break;
            }
            Err(err) => {
                let name = game.get("name").and_then(Value::as_str).unwrap_or("game");
                errors.push(format!("{name}: {}", err.message));
            }
        }
    }

    // A cancelled pass snapshotted little or nothing: stamping `last_auto_at`
    // anyway suppressed the next scheduled cycle for the whole auto-days window.
    if !cancelled {
        let _guard = VAULT_LOCK.lock();
        let mut index = load_index(data_dir);
        if let Some(obj) = index.as_object_mut() {
            obj.insert(
                "last_auto_at".into(),
                Value::String(utc_iso(Timestamp::now())),
            );
        }
        let _ = write_index_locked(&vault_dir_for(data_dir), &index);
    }

    let mut out = Map::new();
    out.insert("snapshotted".into(), json!(snapshotted));
    out.insert("skipped".into(), json!(skipped));
    out.insert("cancelled".into(), json!(cancelled));
    out.insert(
        "errors".into(),
        Value::Array(errors.into_iter().take(20).map(Value::String).collect()),
    );
    Value::Object(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_dir_rejects_escaping_components() {
        let tmp = tempfile::tempdir().unwrap();
        let vault = tmp.path().join("vault");
        for bad_key in ["", ".", "..", "/tmp/victim", "../outside", "g1/nested"] {
            assert!(
                safe_snapshot_dir(&vault, bad_key, "snap1").is_err(),
                "game key {bad_key:?} must be rejected"
            );
        }
        for bad_folder in ["", ".", "..", "../snap", "snap:1"] {
            assert!(
                safe_snapshot_dir(&vault, "g1", bad_folder).is_err(),
                "folder {bad_folder:?} must be rejected"
            );
        }
        let ok = safe_snapshot_dir(&vault, "g1", "snap1").unwrap();
        assert_eq!(ok, resolve_non_strict(&vault.join("g1").join("snap1")));
    }

    #[test]
    fn copy_with_sha256_caps_bytes_and_reports_what_it_wrote() {
        let tmp = tempfile::tempdir().unwrap();
        let src = tmp.path().join("slot1.srm");
        let body = vec![7u8; 4096];
        std::fs::write(&src, &body).unwrap();

        // The digest and byte count describe the copy, not the earlier scan.
        let dest = tmp.path().join("out/copy.srm");
        let (digest, written) = copy_with_sha256(&src, &dest, MAX_SNAPSHOT_BYTES).unwrap();
        assert_eq!(written, body.len() as u64);
        assert_eq!(std::fs::read(&dest).unwrap(), body);
        assert_eq!(digest.len(), 64);

        // A file that outgrew the remaining snapshot budget must abort the copy
        // instead of silently writing past the per-snapshot limit.
        let capped = tmp.path().join("out/capped.srm");
        let err = copy_with_sha256(&src, &capped, (body.len() as u64) - 1).unwrap_err();
        assert_eq!(err.code, "VAULT_LIMIT_EXCEEDED", "err={err:?}");
        // The exact-size budget still succeeds (the cap is inclusive).
        let exact = tmp.path().join("out/exact.srm");
        let (_, written) = copy_with_sha256(&src, &exact, body.len() as u64).unwrap();
        assert_eq!(written, body.len() as u64);
    }

    #[test]
    fn restore_removes_every_extra_file_beyond_the_preview_cap() {
        let tmp = tempfile::tempdir().unwrap();
        let data_dir = tmp.path().join("data");
        let save_dir = tmp.path().join("saves");
        std::fs::create_dir_all(&save_dir).unwrap();
        std::fs::write(save_dir.join("slot1.srm"), b"SAVE").unwrap();
        let game = json!({
            "game_id": "g1",
            "name": "Game",
            "save_paths": [save_dir.to_string_lossy()],
        });
        let created = create_snapshot(&data_dir, &game, "manual", None, None, None, None).unwrap();
        let snapshot_id = created["snapshot_id"].as_str().unwrap().to_owned();
        for index in 0..250 {
            std::fs::write(save_dir.join(format!("extra-{index:03}.bin")), b"new").unwrap();
        }
        let diff = diff_snapshot_with_options(&data_dir, &game, &snapshot_id, true, None).unwrap();
        assert_eq!(
            diff["removed"].as_array().unwrap().len(),
            PREVIEW_BUCKET_LIMIT
        );
        let result =
            restore_snapshot(&data_dir, &game, &snapshot_id, false, true, true, None).unwrap();
        assert_eq!(result["counts"]["removed"].as_u64(), Some(250));
        assert_eq!(
            std::fs::read_dir(&save_dir)
                .unwrap()
                .filter_map(Result::ok)
                .count(),
            1
        );
    }
}
