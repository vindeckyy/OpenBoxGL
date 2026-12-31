//! Media manifest for `<data_dir>/media/manifest.json` mirroring `pkg/state/media_manifest.py`.

use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::Read;
use std::path::Path;
use std::time::UNIX_EPOCH;

use openbox_io::atomic_write_text;
use openbox_platform::resolve_non_strict;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub const MANIFEST_NAME: &str = "manifest.json";
pub const MANIFEST_LOCK_NAME: &str = ".manifest.json.lock";
pub const MANIFEST_FORMAT: &str = "openbox-media-manifest";
pub const MANIFEST_VERSION: u32 = 1;
pub const UNTRACKED_SOURCE: &str = "untracked";

/// Serializes the read-modify-write of `manifest.json` inside this process; the
/// `<media_root>/.manifest.json.lock` file lock covers other processes.
static MANIFEST_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// Run `f` holding the media-manifest lock.
///
/// `record` and `rebuild` both read the whole manifest, change one entry, and
/// write it back. Without a lock, concurrent bulk downloads clobber each
/// other's updates and freshly downloaded media shows up as "untracked".
fn with_manifest_lock<T>(media_root: &Path, f: impl FnOnce() -> T) -> T {
    let _in_process = MANIFEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let lock_path = media_root.join(MANIFEST_LOCK_NAME);
    let _flock =
        openbox_platform::file_lock(&lock_path, true, openbox_platform::DEFAULT_LOCK_TIMEOUT).ok();
    f()
}

/// Resolve a manifest key inside `media_root`, or `None` when the key is not a
/// clean relative POSIX path that stays inside the root.
///
/// `manifest.json` is writable by anything that can write the media folder, and
/// `verify`/`rebuild` stat and SHA-256 hash every key in it. A key such as
/// `../../.ssh/id_rsa` or an absolute path would otherwise read arbitrary files.
fn manifest_path(media_root: &Path, root_resolved: &Path, rel: &str) -> Option<std::path::PathBuf> {
    if rel.is_empty() || rel.contains('\0') || rel.contains('\\') || rel.starts_with('/') {
        return None;
    }
    // Windows drive-relative and UNC prefixes.
    let bytes = rel.as_bytes();
    if bytes.len() >= 2 && bytes[1] == b':' {
        return None;
    }
    if rel
        .split('/')
        .any(|part| part.is_empty() || part == "." || part == ".." || part.ends_with(':'))
    {
        return None;
    }
    let full = media_root.join(rel);
    // A symlink planted under the media root must not redirect the read.
    if !resolve_non_strict(&full).starts_with(root_resolved) {
        return None;
    }
    Some(full)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ManifestEntry {
    pub size: u64,
    pub mtime_ns: u128,
    pub sha256: String,
    pub source: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct VerifyReport {
    pub tracked: usize,
    pub missing: Vec<String>,
    pub changed: Vec<String>,
    pub untracked: Vec<String>,
}

fn sha256_file(path: &Path) -> std::io::Result<String> {
    let mut f = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = f.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

fn file_mtime_ns(meta: &fs::Metadata) -> u128 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

fn build_entry(path: &Path, source: &str) -> std::io::Result<ManifestEntry> {
    let meta = fs::metadata(path)?;
    Ok(ManifestEntry {
        size: meta.len(),
        mtime_ns: file_mtime_ns(&meta),
        sha256: sha256_file(path)?,
        source: source.to_owned(),
    })
}

fn tree_files(media_root: &Path) -> Vec<String> {
    if !media_root.is_dir() {
        return Vec::new();
    }
    let mut found = Vec::new();
    let mut stack = vec![media_root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let p = entry.path();
            let Ok(meta) = fs::symlink_metadata(&p) else {
                continue;
            };
            if meta.file_type().is_symlink() {
                continue;
            }
            if meta.file_type().is_dir() {
                stack.push(p);
                continue;
            }
            if !meta.file_type().is_file() {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            if name == MANIFEST_NAME || name == MANIFEST_LOCK_NAME || name.ends_with(".tmp") {
                continue;
            }
            if let Ok(rel) = p.strip_prefix(media_root) {
                let posix = rel.to_string_lossy().replace('\\', "/");
                found.push(posix);
            }
        }
    }
    found.sort();
    found
}

pub fn load(media_root: &Path) -> BTreeMap<String, ManifestEntry> {
    let Ok(raw) = fs::read_to_string(media_root.join(MANIFEST_NAME)) else {
        return BTreeMap::new();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return BTreeMap::new();
    };
    if val.get("format").and_then(Value::as_str) != Some(MANIFEST_FORMAT) {
        return BTreeMap::new();
    }
    let Some(files) = val.get("files").and_then(Value::as_object) else {
        return BTreeMap::new();
    };
    let mut out = BTreeMap::new();
    for (k, v) in files {
        if let Ok(entry) = serde_json::from_value::<ManifestEntry>(v.clone()) {
            out.insert(k.clone(), entry);
        }
    }
    out
}

fn save(media_root: &Path, entries: &BTreeMap<String, ManifestEntry>) -> std::io::Result<()> {
    fs::create_dir_all(media_root)?;
    let payload = json!({
        "format": MANIFEST_FORMAT,
        "version": MANIFEST_VERSION,
        "files": entries,
    });
    let text = format!(
        "{}\n",
        serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{}".to_owned())
    );
    atomic_write_text(&media_root.join(MANIFEST_NAME), &text, 0o600)?;
    Ok(())
}

pub fn record(media_root: &Path, path: &Path, source: &str) -> Option<String> {
    if !path.is_file() {
        return None;
    }
    let root_res = resolve_non_strict(media_root);
    let path_res = resolve_non_strict(path);
    let rel = path_res
        .strip_prefix(&root_res)
        .ok()?
        .to_string_lossy()
        .replace('\\', "/");
    // Hash outside the lock: the manifest lock only has to cover the
    // read-modify-write of `manifest.json`, not a multi-megabyte file.
    let entry = build_entry(path, source).ok()?;
    with_manifest_lock(media_root, || {
        let mut entries = load(media_root);
        entries.insert(rel.clone(), entry);
        save(media_root, &entries).ok()?;
        Some(rel.clone())
    })
}

pub fn verify(media_root: &Path) -> VerifyReport {
    let entries = load(media_root);
    let root_resolved = resolve_non_strict(media_root);
    let mut missing = Vec::new();
    let mut changed = Vec::new();
    for (rel, entry) in &entries {
        // A key that escapes the media root is treated as gone, so `rebuild`
        // drops it instead of hashing an unrelated file.
        let Some(full) = manifest_path(media_root, &root_resolved, rel) else {
            missing.push(rel.clone());
            continue;
        };
        if !full.is_file() {
            missing.push(rel.clone());
            continue;
        }
        if let Ok(meta) = fs::metadata(&full) {
            if meta.len() == entry.size && file_mtime_ns(&meta) == entry.mtime_ns {
                continue;
            }
            if sha256_file(&full).ok().as_deref() != Some(entry.sha256.as_str()) {
                changed.push(rel.clone());
            }
        } else {
            missing.push(rel.clone());
        }
    }
    let untracked: Vec<String> = tree_files(media_root)
        .into_iter()
        .filter(|rel| !entries.contains_key(rel))
        .collect();
    VerifyReport {
        tracked: entries.len(),
        missing,
        changed,
        untracked,
    }
}

pub fn rebuild(media_root: &Path) -> Value {
    if !media_root.is_dir() {
        return json!({ "added": 0, "refreshed": 0, "dropped": 0 });
    }
    with_manifest_lock(media_root, || {
        let report = verify(media_root);
        let root_resolved = resolve_non_strict(media_root);
        let mut entries = load(media_root);
        for rel in &report.missing {
            entries.remove(rel);
        }
        for rel in &report.changed {
            let src = entries
                .get(rel)
                .map(|e| e.source.clone())
                .unwrap_or_else(|| UNTRACKED_SOURCE.to_owned());
            let Some(full) = manifest_path(media_root, &root_resolved, rel) else {
                continue;
            };
            if let Ok(entry) = build_entry(&full, &src) {
                entries.insert(rel.clone(), entry);
            }
        }
        for rel in &report.untracked {
            let Some(full) = manifest_path(media_root, &root_resolved, rel) else {
                continue;
            };
            if let Ok(entry) = build_entry(&full, UNTRACKED_SOURCE) {
                entries.insert(rel.clone(), entry);
            }
        }
        if !report.missing.is_empty() || !report.changed.is_empty() || !report.untracked.is_empty()
        {
            let _ = save(media_root, &entries);
        }
        json!({
            "added": report.untracked.len(),
            "refreshed": report.changed.len(),
            "dropped": report.missing.len(),
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn media_root(tag: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("openbox-media-{tag}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("covers")).expect("media dir");
        dir
    }

    // RC-28.1: `record` read, changed and wrote the whole manifest with no lock,
    // so concurrent downloads clobbered each other's entries.
    #[test]
    fn concurrent_records_keep_every_entry() {
        let root = media_root("concurrent");
        let mut paths = Vec::new();
        for index in 0..24 {
            let path = root.join("covers").join(format!("shot-{index:02}.png"));
            fs::write(&path, format!("shot-{index}")).expect("write");
            paths.push(path);
        }
        let mut handles = Vec::new();
        for path in &paths {
            let root = root.clone();
            let path = path.clone();
            handles.push(std::thread::spawn(move || {
                record(&root, &path, "capture").expect("record");
            }));
        }
        for handle in handles {
            handle.join().expect("join");
        }
        let entries = load(&root);
        assert_eq!(entries.len(), paths.len(), "a concurrent record was lost");
        let report = verify(&root);
        assert_eq!(report.untracked, Vec::<String>::new());
        assert_eq!(report.missing, Vec::<String>::new());
        let _ = fs::remove_dir_all(&root);
    }

    // RC-28.2: `verify`/`rebuild` joined manifest keys onto the media root with
    // no containment check, stat-ing and hashing arbitrary files.
    #[test]
    fn a_manifest_key_that_escapes_the_media_root_is_never_read() {
        let root = media_root("escape");
        let outside = root
            .parent()
            .unwrap()
            .join(format!("openbox-media-outside-{}.txt", std::process::id()));
        fs::write(&outside, b"outside-bytes").expect("outside file");
        // `../<name>` relative to the media root *is* the outside file; the
        // entry is shaped so a hashing pass would report it as `changed`.
        let escape_key = format!("../{}", outside.file_name().unwrap().to_string_lossy());
        let mut files = serde_json::Map::new();
        for key in [escape_key.clone(), "/etc/passwd".to_owned()] {
            files.insert(
                key,
                json!({"size": outside_len(&outside), "mtime_ns": 1, "sha256": "0".repeat(64), "source": "x"}),
            );
        }
        fs::write(
            root.join(MANIFEST_NAME),
            json!({
                "format": MANIFEST_FORMAT,
                "version": MANIFEST_VERSION,
                "files": files,
            })
            .to_string(),
        )
        .expect("manifest");

        let report = verify(&root);
        assert!(
            report.changed.is_empty(),
            "an escaping key was hashed: {:?}",
            report.changed
        );
        assert!(
            report.missing.contains(&escape_key),
            "the escaping key must be dropped, not read: {:?}",
            report.missing
        );
        assert!(report.missing.iter().any(|key| key == "/etc/passwd"));

        let rebuilt = rebuild(&root);
        assert!(rebuilt["dropped"].as_u64().unwrap_or(0) >= 2);
        assert!(
            load(&root)
                .keys()
                .all(|key| !key.contains("..") && !key.starts_with('/'))
        );
        assert_eq!(fs::read(&outside).expect("outside read"), b"outside-bytes");
        let _ = fs::remove_file(&outside);
        let _ = fs::remove_dir_all(&root);
    }

    fn outside_len(path: &Path) -> u64 {
        fs::metadata(path).map(|m| m.len()).unwrap_or(0)
    }

    // The lock file must never show up as untracked media.
    #[test]
    fn the_manifest_lock_file_is_not_media() {
        let root = media_root("lockfile");
        fs::write(root.join(MANIFEST_LOCK_NAME), b"").expect("lock file");
        let cover = root.join("covers").join("a.png");
        fs::write(&cover, b"a").expect("cover");
        record(&root, &cover, "capture").expect("record");
        let report = verify(&root);
        assert_eq!(report.untracked, Vec::<String>::new());
        let _ = fs::remove_dir_all(&root);
    }
}
