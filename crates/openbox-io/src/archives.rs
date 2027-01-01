//! Safe, cached archive extraction (ZIP + 7z/7zz) mirroring `archives.py`.

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use openbox_platform::{resolve_non_strict, user_symlink_component, which};
use sha2::{Digest, Sha256};
use tempfile::Builder;
use zip::ZipArchive;

pub const MAX_ARCHIVE_MEMBERS: usize = 25_000;
pub const MAX_ARCHIVE_MEMBER_BYTES: u64 = 2 * 1024 * 1024 * 1024;
pub const MAX_ARCHIVE_TOTAL_BYTES: u64 = 8 * 1024 * 1024 * 1024;
pub const MAX_ARCHIVE_LISTING_BYTES: usize = 16 * 1024 * 1024;

#[derive(Debug, Clone, Copy)]
pub struct ArchiveLimits {
    pub max_members: usize,
    pub max_member_bytes: u64,
    pub max_total_bytes: u64,
}

impl Default for ArchiveLimits {
    fn default() -> Self {
        Self {
            max_members: MAX_ARCHIVE_MEMBERS,
            max_member_bytes: MAX_ARCHIVE_MEMBER_BYTES,
            max_total_bytes: MAX_ARCHIVE_TOTAL_BYTES,
        }
    }
}

pub fn extraction_dir(archive: &Path, cache_root: &Path) -> io::Result<PathBuf> {
    let meta = fs::metadata(archive)?;
    let size = meta.len();
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let resolved = resolve_non_strict(archive);
    let input = format!("{}:{size}:{mtime_ns}", resolved.display());
    let digest = hex::encode(Sha256::digest(input.as_bytes()));
    Ok(cache_root.join(&digest[..20]))
}

/// Safely extract a ZIP archive with traversal, symlink, duplicate-entry, and expansion-bomb checks.
pub fn safe_zip_extract<R: Read + Seek>(
    reader: R,
    destination: &Path,
    limits: ArchiveLimits,
) -> Result<(), String> {
    if user_symlink_component(destination).is_some() {
        return Err("Archive destination contains a symlink.".to_owned());
    }
    let root = resolve_non_strict(destination);
    let mut archive = ZipArchive::new(reader).map_err(|e| format!("Invalid ZIP archive: {e}"))?;
    if archive.len() > limits.max_members {
        return Err("Archive contains too many entries.".to_owned());
    }
    let mut total_bytes: u64 = 0;
    let mut seen_names: HashSet<String> = HashSet::new();
    for i in 0..archive.len() {
        let entry = archive
            .by_index(i)
            .map_err(|e| format!("Invalid ZIP entry: {e}"))?;
        let raw_name = entry
            .name()
            .map_err(|e| format!("Invalid ZIP entry name: {e}"))?
            .into_owned();
        let norm_slashes = raw_name.replace('\\', "/");
        if norm_slashes.is_empty() || norm_slashes.contains('\0') {
            return Err(format!("Unsafe archive path: {raw_name}"));
        }
        let rel = Path::new(&norm_slashes);
        if rel.is_absolute()
            || rel.components().any(|c| {
                matches!(
                    c,
                    Component::ParentDir | Component::RootDir | Component::Prefix(_)
                )
            })
        {
            return Err(format!("Unsafe archive path: {raw_name}"));
        }
        let normalized: String = rel
            .components()
            .filter_map(|c| match c {
                Component::Normal(s) => Some(s.to_string_lossy().into_owned()),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join("/");
        let dedup_key = if cfg!(any(windows, target_os = "macos")) {
            normalized.to_lowercase()
        } else {
            normalized
        };
        if !seen_names.insert(dedup_key) {
            return Err(format!("Archive contains a duplicate entry: {raw_name}"));
        }
        let size = entry.size();
        if size > limits.max_member_bytes {
            return Err("Archive member is too large.".to_owned());
        }
        total_bytes = total_bytes
            .checked_add(size)
            .ok_or_else(|| "Archive expands beyond the allowed size.".to_owned())?;
        if total_bytes > limits.max_total_bytes {
            return Err("Archive expands beyond the allowed size.".to_owned());
        }
        let target = resolve_non_strict(&destination.join(rel));
        if target != root && !target.starts_with(&root) {
            return Err(format!("Unsafe archive path: {raw_name}"));
        }
        if let Some(mode) = entry.unix_mode() {
            let ftype = mode & 0o170000;
            if ftype == 0o120000 || ftype == 0o060000 || ftype == 0o020000 || ftype == 0o010000 {
                return Err(format!("Archive links are not supported: {raw_name}"));
            }
        }
    }

    fs::create_dir_all(destination).map_err(|e| e.to_string())?;
    let mut buf = vec![0u8; 1024 * 1024];
    let mut total_written: u64 = 0;
    for i in 0..archive.len() {
        let mut entry = archive.by_index(i).map_err(|e| e.to_string())?;
        let raw_name = entry.name().map_err(|e| e.to_string())?.into_owned();
        let norm_slashes = raw_name.replace('\\', "/");
        let target = destination.join(Path::new(&norm_slashes));
        if entry.is_dir() {
            fs::create_dir_all(&target).map_err(|e| e.to_string())?;
            continue;
        }
        if user_symlink_component(&target).is_some() {
            return Err(format!(
                "Archive destination contains a symlink: {raw_name}"
            ));
        }
        if let Some(parent) = target.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let mut out = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&target)
            .map_err(|e| e.to_string())?;
        let mut written: u64 = 0;
        loop {
            let n = entry.read(&mut buf).map_err(|e| e.to_string())?;
            if n == 0 {
                break;
            }
            written = written
                .checked_add(n as u64)
                .ok_or_else(|| "Archive member is too large.".to_owned())?;
            if written > limits.max_member_bytes {
                drop(out);
                let _ = fs::remove_file(&target);
                return Err("Archive member is too large.".to_owned());
            }
            total_written = total_written
                .checked_add(n as u64)
                .ok_or_else(|| "Archive expands beyond the allowed size.".to_owned())?;
            if total_written > limits.max_total_bytes {
                drop(out);
                let _ = fs::remove_file(&target);
                return Err("Archive expands beyond the allowed size.".to_owned());
            }
            out.write_all(&buf[..n]).map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}

/// Separator `7z l -slt` prints between its archive-level record and the members.
const MEMBER_SEPARATOR_7Z: &str = "----------";

/// Split a `7z l -slt` listing into one record per member.
///
/// The listing starts with an archive-level record (`Physical Size`, no member
/// `Size`) before a `----------` separator and one record per member after it.
/// Only records past the separator describe members, so nothing before it may
/// reach the member checks or the extraction limits.
pub fn parse_7z_records(text: &str) -> Vec<BTreeMap<String, String>> {
    let mut records = Vec::new();
    let mut current = BTreeMap::new();
    let mut members = false;
    for line in text.lines() {
        let stripped = line.trim();
        if !members {
            if stripped == MEMBER_SEPARATOR_7Z {
                members = true;
                current.clear();
            }
            continue;
        }
        if stripped.is_empty() {
            if !current.is_empty() {
                records.push(std::mem::take(&mut current));
            }
            continue;
        }
        if let Some((k, v)) = line.split_once(" = ") {
            current.insert(k.to_owned(), v.to_owned());
        }
    }
    if !current.is_empty() {
        records.push(current);
    }
    records
}

/// Validate one member record; return its size, or 0 for a directory.
pub fn validate_7z_member_record(record: &BTreeMap<String, String>) -> Result<Option<u64>, String> {
    // Every record past the separator is a member: its path, its kind and its
    // declared size are checked whether or not `Size` is present, so a member
    // that omits the field cannot slip past the checks.
    let Some(path) = record.get("Path").filter(|s| !s.is_empty()) else {
        return Err("Archive member has no path.".to_owned());
    };
    if path.contains('\0') {
        return Err(format!("Unsafe archive path: {path}"));
    }
    let normalized = path.replace('\\', "/");
    let p = Path::new(&normalized);
    if p.is_absolute()
        || has_windows_drive(path)
        || p.components().any(|c| {
            matches!(
                c,
                Component::ParentDir | Component::RootDir | Component::Prefix(_)
            )
        })
    {
        return Err(format!("Unsafe archive path: {path}"));
    }
    let attrs = record
        .get("Attributes")
        .map(|s| s.to_lowercase())
        .unwrap_or_default();
    // `7z -slt` marks directories either in `Attributes` (`D drwxr-xr-x`) or with
    // `Folder = +`; neither field is guaranteed, so accept both to keep valid
    // directory entries from being rejected as unsized members.
    let is_directory = record
        .get("Folder")
        .is_some_and(|v| matches!(v.trim(), "+" | "1" | "true" | "True"))
        || attrs.split_whitespace().any(|tok| tok.starts_with('d'));
    let link_fields = ["Symbolic Link", "Hard Link", "Reparse Point"];
    if link_fields.iter().any(|k| record.contains_key(*k))
        || attrs.split_whitespace().any(|tok| tok.starts_with('l'))
    {
        return Err(format!("Archive links are not supported: {path}"));
    }
    let size_field = record.get("Size").map(|s| s.trim()).unwrap_or_default();
    if size_field.is_empty() {
        // A directory owns no member size of its own; every other entry has to
        // declare one so the expansion limits can see it.
        if is_directory {
            return Ok(Some(0));
        }
        return Err("Archive member size is missing.".to_owned());
    }
    let size = size_field
        .parse::<u64>()
        .map_err(|_| "Archive member size is invalid.".to_owned())?;
    if size > MAX_ARCHIVE_MEMBER_BYTES {
        return Err("Archive member is too large.".to_owned());
    }
    Ok(Some(size))
}

/// True when a member name starts with a Windows drive prefix such as `C:`.
fn has_windows_drive(raw: &str) -> bool {
    let mut chars = raw.chars();
    matches!(chars.next(), Some(c) if c.is_ascii_alphabetic()) && chars.next() == Some(':')
}

/// Validate a whole `7z l -slt` listing against the archive member limits.
fn validate_7z_listing(text: &str) -> Result<(), String> {
    let mut members = 0usize;
    let mut total = 0u64;
    for record in &parse_7z_records(text) {
        if let Some(size) = validate_7z_member_record(record)? {
            members += 1;
            total = total.saturating_add(size);
            if members > MAX_ARCHIVE_MEMBERS || total > MAX_ARCHIVE_TOTAL_BYTES {
                return Err("Archive expands beyond the allowed size.".to_owned());
            }
        }
    }
    Ok(())
}

fn validate_extracted_tree(destination: &Path) -> Result<(), String> {
    let root = resolve_non_strict(destination);
    let mut stack = vec![destination.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let entries = fs::read_dir(&dir).map_err(|e| e.to_string())?;
        for entry in entries.flatten() {
            let path = entry.path();
            let meta = fs::symlink_metadata(&path).map_err(|e| e.to_string())?;
            let ft = meta.file_type();
            if ft.is_symlink() {
                return Err(format!(
                    "Archive links are not supported: {}",
                    entry.file_name().to_string_lossy()
                ));
            }
            if !(ft.is_file() || ft.is_dir()) {
                return Err(format!(
                    "Archive special files are not supported: {}",
                    entry.file_name().to_string_lossy()
                ));
            }
            let resolved = resolve_non_strict(&path);
            if resolved != root && !resolved.starts_with(&root) {
                return Err(format!(
                    "Archive extraction escaped its destination: {}",
                    entry.file_name().to_string_lossy()
                ));
            }
            if ft.is_dir() {
                stack.push(path);
            }
        }
    }
    Ok(())
}

pub fn choose_game_file(destination: &Path, member: &str) -> Result<PathBuf, String> {
    if !member.is_empty() {
        let raw = destination.join(member);
        if fs::symlink_metadata(&raw)
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false)
        {
            return Err("Archive member is a symlink.".to_owned());
        }
        let selected = resolve_non_strict(&raw);
        let root = resolve_non_strict(destination);
        if !selected.starts_with(&root) || !selected.is_file() {
            return Err(format!("Archive member not found: {member}"));
        }
        return Ok(selected);
    }
    let ignored = ["txt", "nfo", "diz", "jpg", "jpeg", "png", "gif", "pdf"];
    let mut best: Option<(u64, PathBuf)> = None;
    let mut stack = vec![destination.to_path_buf()];
    while let Some(dir) = stack.pop() {
        if let Ok(entries) = fs::read_dir(&dir) {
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
                if p.file_name().and_then(|n| n.to_str()) == Some(".complete") {
                    continue;
                }
                let ext = p
                    .extension()
                    .and_then(|e| e.to_str())
                    .map(str::to_lowercase)
                    .unwrap_or_default();
                if ignored.contains(&ext.as_str()) {
                    continue;
                }
                let size = meta.len();
                if best.as_ref().is_none_or(|(bsize, _)| size > *bsize) {
                    best = Some((size, p));
                }
            }
        }
    }
    best.map(|(_, p)| p)
        .ok_or_else(|| "No launchable file was found in the archive.".to_owned())
}

fn open_regular_nofollow(path: &Path) -> Result<File, String> {
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
    }
    let file = opts.open(path).map_err(|e| e.to_string())?;
    let meta = file.metadata().map_err(|e| e.to_string())?;
    if !meta.is_file() {
        return Err("Archive source must be a regular file.".to_owned());
    }
    if meta.len() > MAX_ARCHIVE_TOTAL_BYTES {
        return Err("Archive source is too large.".to_owned());
    }
    Ok(file)
}

/// Extract a cached game archive (ZIP natively, 7z/RAR via O_NOFOLLOW snapshot + `7z`/`7zz`).
pub fn extract_game(archive: &Path, cache_root: &Path, member: &str) -> Result<PathBuf, String> {
    if fs::symlink_metadata(archive)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err("Archive source is a symlink.".to_owned());
    }
    let destination = extraction_dir(archive, cache_root).map_err(|e| e.to_string())?;
    if fs::symlink_metadata(&destination)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err("Archive cache destination is a symlink.".to_owned());
    }
    let parent = destination.parent().unwrap_or(cache_root);
    fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    let lock_path = destination.with_extension("lock");
    let _extract_guard =
        openbox_platform::file_lock(&lock_path, true, openbox_platform::DEFAULT_LOCK_TIMEOUT)
            .map_err(|e| e.to_string())?;
    let complete = destination.join(".complete");
    if !complete.is_file() {
        let staging_dir = Builder::new()
            .prefix(&format!(
                ".{}.extracting-",
                destination
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_else(|| "arc".to_owned())
            ))
            .tempdir_in(parent)
            .map_err(|e| e.to_string())?;
        let staging = staging_dir.path().to_path_buf();
        let ext = archive
            .extension()
            .and_then(|e| e.to_str())
            .map(str::to_lowercase)
            .unwrap_or_default();
        if ext == "zip" {
            let file = open_regular_nofollow(archive)?;
            safe_zip_extract(file, &staging, ArchiveLimits::default())?;
        } else {
            let mut src = open_regular_nofollow(archive)?;
            let mut snap = Builder::new()
                .prefix(".openbox-archive-")
                .suffix(&format!(".{ext}"))
                .tempfile_in(parent)
                .map_err(|e| e.to_string())?;
            io::copy(&mut src, &mut snap).map_err(|e| e.to_string())?;
            snap.flush().map_err(|e| e.to_string())?;
            let extractor = which("7z")
                .or_else(|| which("7zz"))
                .ok_or_else(|| "7z or 7zz is required to extract this archive.".to_owned())?;
            // Validate 7z listing under 16 MiB cap & 60s timeout. `-p-` and a null
            // stdin keep an encrypted archive from blocking on a password prompt.
            let mut l_cmd = Command::new(&extractor);
            l_cmd
                .args(["l", "-slt", "-p-"])
                .arg(snap.path())
                .stdin(Stdio::null());
            let l_out = openbox_platform::run_command_timeout(
                l_cmd,
                Duration::from_secs(60),
                MAX_ARCHIVE_LISTING_BYTES + 1,
            )
            .map_err(|e| {
                if e.kind() == io::ErrorKind::TimedOut {
                    "7z listing timed out.".to_owned()
                } else {
                    e.to_string()
                }
            })?;
            if l_out.stdout.len() > MAX_ARCHIVE_LISTING_BYTES {
                return Err("Archive listing is too large.".to_owned());
            }
            if !l_out.status.success() {
                return Err("7z could not inspect the archive.".to_owned());
            }
            validate_7z_listing(&String::from_utf8_lossy(&l_out.stdout))?;
            let mut x_cmd = Command::new(&extractor);
            x_cmd
                .args(["x", "-y", "-p-", "-snl-", "-snh-"])
                .arg(format!("-o{}", staging.display()))
                .arg(snap.path())
                .stdin(Stdio::null());
            let x_out =
                openbox_platform::run_command_timeout(x_cmd, Duration::from_secs(300), 64 * 1024)
                    .map_err(|e| {
                    if e.kind() == io::ErrorKind::TimedOut {
                        "7z extraction timed out.".to_owned()
                    } else {
                        e.to_string()
                    }
                })?;
            if !x_out.status.success() {
                return Err("7z extraction failed.".to_owned());
            }
        }
        validate_extracted_tree(&staging)?;
        File::create(staging.join(".complete")).map_err(|e| e.to_string())?;
        if destination.exists() {
            let _ = fs::remove_dir_all(&destination);
        }
        let staging_kept = staging_dir.keep();
        if let Err(err) = fs::rename(&staging_kept, &destination) {
            let _ = fs::remove_dir_all(&staging_kept);
            return Err(err.to_string());
        }
    }
    choose_game_file(&destination, member)
}

/// A tool able to list archive members: a `7z` flavour or `bsdtar`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArchiveLister {
    SevenZip(PathBuf),
    Bsdtar(PathBuf),
}

/// The first of `7z`, `7zz`, `7za` on PATH, else `bsdtar` (libarchive lists 7z and RAR too).
pub fn find_7z_or_bsdtar() -> Option<ArchiveLister> {
    for name in ["7z", "7zz", "7za"] {
        if let Some(found) = which(name) {
            return Some(ArchiveLister::SevenZip(found));
        }
    }
    which("bsdtar").map(ArchiveLister::Bsdtar)
}

/// Normalize one archive member name to a safe forward-slash relative path.
///
/// Directories (trailing slash), empty names, absolute paths, drive prefixes,
/// NUL bytes and `..` traversal all yield `None`, so a listing only ever names
/// members that `extract_game` could also place inside its destination.
pub fn normalize_member_name(raw: &str) -> Option<String> {
    if raw.is_empty() || raw.contains('\0') || has_windows_drive(raw) {
        return None;
    }
    let slashed = raw.replace('\\', "/");
    if slashed.ends_with('/') || slashed.starts_with('/') {
        return None;
    }
    let mut parts = Vec::new();
    for part in slashed.split('/') {
        match part {
            "" | "." => continue,
            ".." => return None,
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        return None;
    }
    Some(parts.join("/"))
}

fn archive_kind(path: &Path) -> String {
    path.extension()
        .and_then(|e| e.to_str())
        .map(str::to_ascii_lowercase)
        .unwrap_or_default()
}

fn list_zip_members(path: &Path) -> Result<Vec<String>, String> {
    let file = open_regular_nofollow(path)?;
    let mut archive = ZipArchive::new(file).map_err(|e| format!("Invalid ZIP archive: {e}"))?;
    if archive.len() > MAX_ARCHIVE_MEMBERS {
        return Err("Archive contains too many entries.".to_owned());
    }
    let mut out = Vec::new();
    for i in 0..archive.len() {
        // `by_index_raw` reads the central directory entry only: nothing is inflated.
        let entry = archive
            .by_index_raw(i)
            .map_err(|e| format!("Invalid ZIP entry: {e}"))?;
        if entry.is_dir() {
            continue;
        }
        if let Some(mode) = entry.unix_mode() {
            let ftype = mode & 0o170000;
            if ftype != 0 && ftype != 0o100000 {
                continue;
            }
        }
        let Ok(name) = entry.name() else {
            continue;
        };
        if let Some(normalized) = normalize_member_name(&name) {
            out.push(normalized);
        }
    }
    Ok(out)
}

fn list_7z_members(tool: &Path, path: &Path) -> Result<Vec<String>, String> {
    let mut cmd = Command::new(tool);
    cmd.args(["l", "-slt", "-p-", "--"])
        .arg(path)
        .stdin(Stdio::null());
    let out = openbox_platform::run_command_timeout(
        cmd,
        Duration::from_secs(60),
        MAX_ARCHIVE_LISTING_BYTES + 1,
    )
    .map_err(|e| {
        if e.kind() == io::ErrorKind::TimedOut {
            "Archive listing timed out.".to_owned()
        } else {
            e.to_string()
        }
    })?;
    if out.stdout.len() > MAX_ARCHIVE_LISTING_BYTES {
        return Err("Archive listing is too large.".to_owned());
    }
    if !out.status.success() {
        return Err("The archive could not be listed.".to_owned());
    }
    members_from_7z_listing(&String::from_utf8_lossy(&out.stdout))
}

/// Regular file members of a `7z l -slt` listing (directories and links skipped).
pub fn members_from_7z_listing(text: &str) -> Result<Vec<String>, String> {
    let records = parse_7z_records(text);
    if records.len() > MAX_ARCHIVE_MEMBERS {
        return Err("Archive contains too many entries.".to_owned());
    }
    let mut out = Vec::new();
    for record in &records {
        let attrs = record
            .get("Attributes")
            .map(|s| s.to_lowercase())
            .unwrap_or_default();
        let is_dir = record
            .get("Folder")
            .is_some_and(|v| matches!(v.trim(), "+" | "1" | "true" | "True"))
            || attrs.split_whitespace().any(|tok| tok.starts_with('d'));
        if is_dir {
            continue;
        }
        let is_link = ["Symbolic Link", "Hard Link", "Reparse Point"]
            .iter()
            .any(|k| record.contains_key(*k))
            || attrs.split_whitespace().any(|tok| tok.starts_with('l'));
        if is_link {
            continue;
        }
        if let Some(name) = record.get("Path").and_then(|p| normalize_member_name(p)) {
            out.push(name);
        }
    }
    Ok(out)
}

/// Regular file members of a `bsdtar -tf` listing.
pub fn members_from_bsdtar_listing(text: &str) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    for line in text.lines() {
        if out.len() >= MAX_ARCHIVE_MEMBERS {
            return Err("Archive contains too many entries.".to_owned());
        }
        if let Some(name) = normalize_member_name(line.trim_end_matches('\r')) {
            out.push(name);
        }
    }
    Ok(out)
}

fn list_bsdtar_members(tool: &Path, path: &Path) -> Result<Vec<String>, String> {
    let mut cmd = Command::new(tool);
    cmd.arg("-tf").arg(path).stdin(Stdio::null());
    let out = openbox_platform::run_command_timeout(
        cmd,
        Duration::from_secs(60),
        MAX_ARCHIVE_LISTING_BYTES + 1,
    )
    .map_err(|e| {
        if e.kind() == io::ErrorKind::TimedOut {
            "Archive listing timed out.".to_owned()
        } else {
            e.to_string()
        }
    })?;
    if out.stdout.len() > MAX_ARCHIVE_LISTING_BYTES {
        return Err("Archive listing is too large.".to_owned());
    }
    if !out.status.success() {
        return Err("The archive could not be listed.".to_owned());
    }
    members_from_bsdtar_listing(&String::from_utf8_lossy(&out.stdout))
}

/// List the regular-file members of a `.zip`, `.7z` or `.rar` without extracting it.
///
/// ZIP is read from its central directory natively; 7z and RAR go through
/// `7z`/`7zz`/`7za l -slt -p-` (no password prompt, 60 s timeout, 16 MiB
/// listing cap) or, when no 7-Zip is installed, `bsdtar -tf`. Directories are
/// skipped and member paths come back as normalized forward-slash relative paths.
pub fn list_archive_members(path: &Path) -> Result<Vec<String>, String> {
    if fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err("Archive source is a symlink.".to_owned());
    }
    match archive_kind(path).as_str() {
        "zip" => list_zip_members(path),
        "7z" | "rar" => {
            open_regular_nofollow(path)?;
            match find_7z_or_bsdtar() {
                Some(ArchiveLister::SevenZip(tool)) => list_7z_members(&tool, path),
                Some(ArchiveLister::Bsdtar(tool)) => list_bsdtar_members(&tool, path),
                None => Err("7z, 7zz, 7za or bsdtar is required to list this archive.".to_owned()),
            }
        }
        other => Err(format!("Unsupported archive type: .{other}")),
    }
}

/// Read up to `max_bytes` from the start of one ZIP member, plus its uncompressed size.
///
/// Used to sniff a disc or cartridge header inside a zipped ROM without
/// extracting it; the member is streamed and the read stops at the cap.
pub fn read_zip_member_prefix(
    path: &Path,
    member: &str,
    max_bytes: usize,
) -> Result<(Vec<u8>, u64), String> {
    let file = open_regular_nofollow(path)?;
    let mut archive = ZipArchive::new(file).map_err(|e| format!("Invalid ZIP archive: {e}"))?;
    if archive.len() > MAX_ARCHIVE_MEMBERS {
        return Err("Archive contains too many entries.".to_owned());
    }
    let mut index = None;
    for i in 0..archive.len() {
        let entry = archive.by_index_raw(i).map_err(|e| e.to_string())?;
        if entry.is_dir() {
            continue;
        }
        if entry
            .name()
            .ok()
            .and_then(|n| normalize_member_name(&n))
            .as_deref()
            == Some(member)
        {
            index = Some(i);
            break;
        }
    }
    let index = index.ok_or_else(|| format!("Archive member not found: {member}"))?;
    let entry = archive.by_index(index).map_err(|e| e.to_string())?;
    let size = entry.size();
    let mut buf = Vec::with_capacity(max_bytes.min(size as usize));
    entry
        .take(max_bytes as u64)
        .read_to_end(&mut buf)
        .map_err(|e| e.to_string())?;
    Ok((buf, size))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_zip(path: &Path, entries: &[(&str, &[u8])]) {
        let file = File::create(path).unwrap();
        let mut zip = zip::ZipWriter::new(file);
        let opts: zip::write::SimpleFileOptions = zip::write::SimpleFileOptions::default();
        for (name, data) in entries {
            if name.ends_with('/') {
                zip.add_directory(*name, opts).unwrap();
            } else {
                zip.start_file(*name, opts).unwrap();
                zip.write_all(data).unwrap();
            }
        }
        zip.finish().unwrap();
    }

    #[test]
    fn list_archive_members_reads_zip_without_extracting() {
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("game.zip");
        write_zip(
            &archive,
            &[
                ("roms/", b""),
                ("roms/game.gba", b"rom"),
                ("readme.txt", b"hi"),
            ],
        );
        let members = list_archive_members(&archive).unwrap();
        assert_eq!(members, vec!["roms/game.gba", "readme.txt"]);
        // Nothing was extracted next to the archive.
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        let (prefix, size) = read_zip_member_prefix(&archive, "roms/game.gba", 2).unwrap();
        assert_eq!(prefix, b"ro");
        assert_eq!(size, 3);
        assert!(read_zip_member_prefix(&archive, "missing.gba", 2).is_err());
    }

    #[test]
    fn normalize_member_name_rejects_unsafe_and_directory_entries() {
        assert_eq!(
            normalize_member_name("a\\b\\game.sfc").as_deref(),
            Some("a/b/game.sfc")
        );
        assert_eq!(
            normalize_member_name("./x/./y.nes").as_deref(),
            Some("x/y.nes")
        );
        for bad in [
            "",
            "dir/",
            "dir\\",
            "/etc/passwd",
            "../x.gba",
            "C:\\x.gba",
            "a\0b",
        ] {
            assert_eq!(normalize_member_name(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn listings_from_7z_and_bsdtar_skip_directories_and_links() {
        let text = listing(&[
            "Path = roms\nAttributes = D drwxr-xr-x\nSize = 0",
            "Path = roms\\game.cue\nSize = 12\nAttributes = A -rw-r--r--",
            "Path = roms/game.bin\nSize = 12",
            "Path = link.bin\nSize = 4\nAttributes = A lrwxrwxrwx",
            "Path = ../evil.bin\nSize = 4",
        ]);
        assert_eq!(
            members_from_7z_listing(&text).unwrap(),
            vec!["roms/game.cue", "roms/game.bin"]
        );
        assert_eq!(
            members_from_bsdtar_listing("roms/\nroms/game.iso\r\n../x\nreadme.nfo\n").unwrap(),
            vec!["roms/game.iso", "readme.nfo"]
        );
    }

    #[test]
    fn list_archive_members_refuses_unknown_types_and_symlinks() {
        let dir = tempfile::tempdir().unwrap();
        let other = dir.path().join("game.tar");
        fs::write(&other, b"x").unwrap();
        assert!(list_archive_members(&other).is_err());
        #[cfg(unix)]
        {
            let real = dir.path().join("real.zip");
            write_zip(&real, &[("a.nes", b"x")]);
            let link = dir.path().join("link.zip");
            std::os::unix::fs::symlink(&real, &link).unwrap();
            assert!(list_archive_members(&link).is_err());
        }
    }

    #[test]
    fn list_archive_members_lists_7z_when_a_lister_exists() {
        let Some(ArchiveLister::SevenZip(tool)) = find_7z_or_bsdtar() else {
            return;
        };
        let dir = tempfile::tempdir().unwrap();
        let src = dir.path().join("src");
        fs::create_dir_all(src.join("sub")).unwrap();
        fs::write(src.join("sub/game.nes"), b"NES\x1a").unwrap();
        let archive = dir.path().join("game.7z");
        let status = Command::new(tool)
            .current_dir(&src)
            .args(["a", "-bd"])
            .arg(&archive)
            .arg("sub")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        if !status.is_ok_and(|s| s.success()) {
            return;
        }
        assert_eq!(
            list_archive_members(&archive).unwrap(),
            vec!["sub/game.nes"]
        );
    }

    /// A `7z l -slt` listing: archive-level record, separator, then members.
    fn listing(members: &[&str]) -> String {
        let mut text = String::from(
            "7-Zip 24.09 (x64) : Copyright (c) 1999-2024 Igor Pavlov : 2024-11-29\n\
             \n\
             Scanning the drive for archives:\n\
             1 file, 1234 bytes (2 KiB)\n\
             \n\
             Listing archive: /tmp/listing.7z\n\
             \n\
             --\n\
             Path = /tmp/listing.7z\n\
             Type = 7z\n\
             Physical Size = 1234\n\
             Headers Size = 138\n\
             \n\
             ----------\n",
        );
        text.push_str(&members.join("\n\n"));
        text
    }

    #[test]
    fn parse_7z_records_starts_after_the_archive_separator() {
        let text = listing(&[
            "Path = roms\nAttributes = D drwxr-xr-x\nSize = 0",
            "Path = roms/game.sfc\nSize = 12\nAttributes = A -rw-r--r--",
        ]);
        let records = parse_7z_records(&text);
        assert_eq!(records.len(), 2, "records={records:?}");
        // The archive-level record has an absolute path and no member `Size`;
        // it must never be treated as an entry.
        assert_eq!(records[0].get("Path").map(String::as_str), Some("roms"));
        assert_eq!(
            records[1].get("Path").map(String::as_str),
            Some("roms/game.sfc")
        );
        assert!(records.iter().all(|r| !r.contains_key("Physical Size")));
        assert!(parse_7z_records("Path = /tmp/listing.7z\nPhysical Size = 12").is_empty());
    }

    #[test]
    fn validate_7z_listing_rejects_unsized_traversal_members() {
        for crafted in [
            "Path = ../escape.rom",
            "Path = ..\\escape.rom",
            "Path = roms/../../../escape.rom",
            "Path = /etc/passwd",
            "Path = C:\\Windows\\evil.dll",
            "Path = c:escape.rom",
            "Path = a\0b.rom\nSize = 4",
        ] {
            let err = validate_7z_listing(&listing(&[crafted])).unwrap_err();
            assert!(err.contains("Unsafe archive path"), "{crafted}: {err}");
        }

        let err = validate_7z_listing(&listing(&["Path = game.rom"])).unwrap_err();
        assert!(err.contains("size is missing"), "err={err}");

        let err = validate_7z_listing(&listing(&["Path = game.rom\nSize = "])).unwrap_err();
        assert!(err.contains("size is missing"), "err={err}");

        let err = validate_7z_listing(&listing(&["Path = game.rom\nSize = huge"])).unwrap_err();
        assert!(err.contains("size is invalid"), "err={err}");
    }

    #[test]
    fn validate_7z_listing_rejects_links_without_a_size() {
        for crafted in [
            "Path = link.rom\nSize = 7\nAttributes = A lrwxrwxrwx\nSymbolic Link = game.rom",
            "Path = hard.rom\nAttributes = A\nHard Link = game.rom",
            "Path = link.rom\nAttributes = A lrwxrwxrwx",
            "Path = junction\nAttributes = D reparse point\nReparse Point = x",
        ] {
            let err = validate_7z_listing(&listing(&[crafted])).unwrap_err();
            assert!(err.contains("links are not supported"), "{crafted}: {err}");
        }
    }

    #[test]
    fn validate_7z_listing_keeps_directories_and_plain_members() {
        validate_7z_listing(&listing(&[
            "Path = roms\nAttributes = D drwxr-xr-x",
            "Path = roms/game.sfc\nSize = 12\nAttributes = A -rw-r--r--",
        ]))
        .unwrap();

        let directory = BTreeMap::from([
            ("Path".to_owned(), "roms".to_owned()),
            ("Attributes".to_owned(), "D drwxr-xr-x".to_owned()),
        ]);
        assert_eq!(validate_7z_member_record(&directory), Ok(Some(0)));
        // Some 7z builds mark directories only with `Folder = +` (and emit an
        // empty `Size = `), so both markers must keep the entry valid.
        for record in [
            BTreeMap::from([
                ("Path".to_owned(), "roms".to_owned()),
                ("Folder".to_owned(), "+".to_owned()),
                ("Size".to_owned(), String::new()),
            ]),
            BTreeMap::from([
                ("Path".to_owned(), "roms".to_owned()),
                ("Folder".to_owned(), "+".to_owned()),
            ]),
        ] {
            assert_eq!(validate_7z_member_record(&record), Ok(Some(0)));
        }
        // A file record may not omit its size, `Folder = -` included.
        let file_without_size = BTreeMap::from([
            ("Path".to_owned(), "roms".to_owned()),
            ("Folder".to_owned(), "-".to_owned()),
            ("Size".to_owned(), String::new()),
        ]);
        assert_eq!(
            validate_7z_member_record(&file_without_size),
            Err("Archive member size is missing.".to_owned())
        );
        let member = BTreeMap::from([
            ("Path".to_owned(), "roms/game.sfc".to_owned()),
            ("Size".to_owned(), "12".to_owned()),
        ]);
        assert_eq!(validate_7z_member_record(&member), Ok(Some(12)));
    }

    #[test]
    fn validate_7z_listing_enforces_limits_on_the_last_record() {
        // Each member fits the per-member cap; together they do not.
        let oversized: Vec<String> = (0..5)
            .map(|i| format!("Path = big{i}.bin\nSize = {MAX_ARCHIVE_MEMBER_BYTES}"))
            .collect();
        let borrowed: Vec<&str> = oversized.iter().map(String::as_str).collect();
        let err = validate_7z_listing(&listing(&borrowed)).unwrap_err();
        assert!(err.contains("beyond the allowed size"), "err={err}");

        let members: Vec<String> = (0..=MAX_ARCHIVE_MEMBERS)
            .map(|i| format!("Path = rom{i}.bin\nSize = 1"))
            .collect();
        let borrowed: Vec<&str> = members.iter().map(String::as_str).collect();
        let err = validate_7z_listing(&listing(&borrowed)).unwrap_err();
        assert!(err.contains("beyond the allowed size"), "err={err}");
    }
}
