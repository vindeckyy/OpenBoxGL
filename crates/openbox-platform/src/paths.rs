//! Path containment, identifier/filename validation, symlink detection, and platform data directories.
//! Mirrors `pkg/platform_compat.py`.

use std::env;
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::LazyLock;

use regex::Regex;
use thiserror::Error;
use unicode_normalization::UnicodeNormalization;

use crate::features::{IS_MACOS, IS_WINDOWS};

pub const MAX_FILENAME_COMPONENT: usize = 200;

static SAFE_IDENTIFIER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$").expect("valid safe id re"));

const WINDOWS_RESERVED_NAMES: &[&str] = &[
    "con", "prn", "aux", "nul", "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8",
    "com9", "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
];

const MACOS_SYSTEM_LINK_ROOTS: &[&str] = &["/private/", "/System/Volumes/Data/"];

#[derive(Debug, Error)]
#[error("{0}")]
pub struct UnsafeIdentifier(pub String);

/// Stable identity for a file, so hardlink aliases collapse to one entry:
/// device/inode on Unix, volume serial + file index on Windows. `None` when
/// the platform does not report one (callers fall back to the canonical path).
pub fn file_identity_key(path: &Path) -> Option<String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let meta = fs::metadata(path).ok()?;
        Some(format!("{}:{}", meta.dev(), meta.ino()))
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Storage::FileSystem::{
            BY_HANDLE_FILE_INFORMATION, GetFileInformationByHandle,
        };
        let file = fs::File::open(path).ok()?;
        // SAFETY: BY_HANDLE_FILE_INFORMATION is plain data; zero is valid.
        let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
        // SAFETY: handle is a live open file; info is a valid out pointer.
        let ok = unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) };
        if ok == 0 {
            return None;
        }
        let index = (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow);
        Some(format!("{}:{index}", info.dwVolumeSerialNumber))
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = path;
        None
    }
}

/// Return `value` if safe to use as a single path component.
pub fn safe_identifier(value: &str, field: &str) -> Result<String, UnsafeIdentifier> {
    let text = value.trim();
    if text.is_empty() {
        return Err(UnsafeIdentifier(format!("{field} is required")));
    }
    if !SAFE_IDENTIFIER_RE.is_match(text) {
        return Err(UnsafeIdentifier(format!(
            "{field} contains characters that are not allowed in a path component"
        )));
    }
    if text == "." || text == ".." || text.starts_with('.') {
        return Err(UnsafeIdentifier(format!(
            "{field} must not start with a dot"
        )));
    }
    Ok(text.to_owned())
}

/// Return `value` if safe as a single filename component (allows spaces/parentheses, rejects traversal/control/Windows device names).
pub fn safe_filename_component(value: &str, field: &str) -> Result<String, UnsafeIdentifier> {
    let text = value.trim();
    if text.is_empty() {
        return Err(UnsafeIdentifier(format!("{field} is required")));
    }
    if text.chars().count() > MAX_FILENAME_COMPONENT {
        return Err(UnsafeIdentifier(format!(
            "{field} is longer than {MAX_FILENAME_COMPONENT} characters"
        )));
    }
    if text.contains('/') || text.contains('\\') {
        return Err(UnsafeIdentifier(format!(
            "{field} must not contain a path separator"
        )));
    }
    if text.contains(':') {
        // A colon moves the write without containing a separator: Windows reads
        // `name.txt:stream` as an NTFS alternate data stream and `C:name.txt`
        // as a drive-relative path.
        return Err(UnsafeIdentifier(format!(
            "{field} must not contain a colon"
        )));
    }
    if text == "." || text == ".." || text.starts_with("..") {
        return Err(UnsafeIdentifier(format!(
            "{field} must not be a relative path component"
        )));
    }
    if text
        .chars()
        .any(|c| (c as u32) < 0x20 || (c as u32) == 0x7F)
    {
        return Err(UnsafeIdentifier(format!(
            "{field} must not contain control characters"
        )));
    }
    if text != text.trim_matches('.') {
        return Err(UnsafeIdentifier(format!(
            "{field} must not begin or end with a dot"
        )));
    }
    let stem = text.split('.').next().unwrap_or("").to_lowercase();
    if WINDOWS_RESERVED_NAMES.contains(&stem.as_str()) {
        return Err(UnsafeIdentifier(format!(
            "{field} is a reserved device name on Windows"
        )));
    }
    Ok(text.to_owned())
}

/// Maximum number of symlink dereferences performed while resolving a single path.
const MAX_SYMLINK_HOPS: usize = 40;

/// One queued path component while walking a path component-by-component.
enum PendingComponent {
    Prefix(std::ffi::OsString),
    Root,
    Parent,
    Normal(std::ffi::OsString),
}

fn enqueue_components(
    path: &Path,
    front: bool,
    queue: &mut std::collections::VecDeque<PendingComponent>,
) {
    let components: Vec<PendingComponent> = path
        .components()
        .filter_map(|component| match component {
            Component::Prefix(prefix) => {
                Some(PendingComponent::Prefix(prefix.as_os_str().to_os_string()))
            }
            Component::RootDir => Some(PendingComponent::Root),
            Component::CurDir => None,
            Component::ParentDir => Some(PendingComponent::Parent),
            Component::Normal(name) => Some(PendingComponent::Normal(name.to_os_string())),
        })
        .collect();
    if front {
        for component in components.into_iter().rev() {
            queue.push_front(component);
        }
    } else {
        queue.extend(components);
    }
}

/// Resolve a path lexically + through symlinks (and Windows NTFS directory junctions),
/// matching Python's `Path.resolve(strict=False)`.
///
/// Fails closed with `Err(UnsafeIdentifier)` when symlink dereferencing exceeds
/// [`MAX_SYMLINK_HOPS`] or `fs::read_link` fails on a link component, preventing a
/// crafted chain of `hop -> .` symlinks from exhausting the hop cap and leaving a
/// trailing escaping symlink unexpanded.
fn resolve_non_strict_inner(path: &Path) -> Result<PathBuf, UnsafeIdentifier> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    };
    let mut queue = std::collections::VecDeque::new();
    enqueue_components(&abs, false, &mut queue);
    let mut resolved = PathBuf::new();
    let mut hops = 0usize;
    while let Some(component) = queue.pop_front() {
        match component {
            PendingComponent::Prefix(prefix) => resolved.push(prefix),
            PendingComponent::Root => resolved.push(Path::new(std::path::MAIN_SEPARATOR_STR)),
            PendingComponent::Parent => {
                resolved.pop();
            }
            PendingComponent::Normal(name) => {
                let candidate = resolved.join(&name);
                let is_link = fs::symlink_metadata(&candidate)
                    .map(|meta| is_link_component(&candidate, &meta))
                    .unwrap_or(false);
                if !is_link {
                    resolved.push(&name);
                    continue;
                }
                hops += 1;
                if hops > MAX_SYMLINK_HOPS {
                    return Err(UnsafeIdentifier(
                        "too many symlink levels while resolving path".to_owned(),
                    ));
                }
                let target = fs::read_link(&candidate).map_err(|_| {
                    UnsafeIdentifier("unable to dereference link component".to_owned())
                })?;
                if target.is_absolute() {
                    resolved = PathBuf::new();
                }
                enqueue_components(&target, true, &mut queue);
            }
        }
    }
    Ok(resolved)
}

/// Resolve a path lexically + through symlinks, matching Python's `Path.resolve(strict=False)`.
///
/// The path is walked component-by-component: `.` is dropped, `..` pops the previous
/// component *after* symlink resolution, and every symlink/junction component is
/// dereferenced via `read_link` even when the link target does not exist, so a `..`
/// behind a symlink can never smuggle a path outside its permitted directory.
pub fn resolve_non_strict(path: &Path) -> PathBuf {
    resolve_non_strict_inner(path).unwrap_or_else(|_| {
        // Keep the deterministic non-fallible signature for non-security callers;
        // security-sensitive containment checks call `resolve_non_strict_checked`.
        let abs = if path.is_absolute() {
            path.to_path_buf()
        } else {
            env::current_dir()
                .unwrap_or_else(|_| PathBuf::from("."))
                .join(path)
        };
        normalize_lexical(&abs)
    })
}

/// Fallible counterpart to [`resolve_non_strict`] that fails closed on symlink loops
/// or unreadable link components.
pub fn resolve_non_strict_checked(path: &Path) -> Result<PathBuf, UnsafeIdentifier> {
    resolve_non_strict_inner(path)
}

fn normalize_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// Join `parts` onto `base` and assert the resolved path stays inside `base`.
pub fn contained_path(base: &Path, parts: &[&str]) -> Result<PathBuf, UnsafeIdentifier> {
    let base_resolved = resolve_non_strict_checked(base)?;
    let mut candidate = base_resolved.clone();
    for part in parts {
        candidate.push(part);
    }
    let resolved = resolve_non_strict_checked(&candidate)?;
    if resolved != base_resolved && !resolved.starts_with(&base_resolved) {
        return Err(UnsafeIdentifier(
            "resolved path escapes its permitted directory".to_owned(),
        ));
    }
    Ok(resolved)
}

pub fn home_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        env::var_os("USERPROFILE")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .or_else(|| {
                let drive = env::var_os("HOMEDRIVE")?;
                let path = env::var_os("HOMEPATH")?;
                let mut combined = drive;
                combined.push(path);
                Some(PathBuf::from(combined))
            })
    }
    #[cfg(not(windows))]
    {
        env::var_os("HOME")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
    }
}

pub fn expand_user(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if (text == "~" || text.starts_with("~/") || (IS_WINDOWS && text.starts_with("~\\")))
        && let Some(home) = home_dir()
    {
        if text == "~" {
            return home;
        }
        return home.join(&text[2..]);
    }
    path.to_path_buf()
}

pub fn default_data_dir() -> PathBuf {
    if IS_WINDOWS {
        if let Some(base) = env::var_os("LOCALAPPDATA")
            .filter(|v| !v.is_empty())
            .or_else(|| env::var_os("APPDATA").filter(|v| !v.is_empty()))
        {
            return PathBuf::from(base).join("openbox-game-launcher");
        }
        if let Some(home) = home_dir() {
            return home
                .join("AppData")
                .join("Local")
                .join("openbox-game-launcher");
        }
        return env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join("openbox-game-launcher");
    }
    if IS_MACOS {
        if let Some(home) = home_dir() {
            return home
                .join("Library")
                .join("Application Support")
                .join("openbox-game-launcher");
        }
        return env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join("openbox-game-launcher");
    }
    if let Some(home) = home_dir() {
        return home
            .join(".local")
            .join("share")
            .join("openbox-game-launcher");
    }
    env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("openbox-game-launcher")
}

/// Return OpenBox data dir, honoring `OPENBOX_DATA_DIR`.
pub fn resolved_data_dir() -> PathBuf {
    if let Some(custom) = env::var_os("OPENBOX_DATA_DIR").filter(|v| !v.is_empty()) {
        return expand_user(&PathBuf::from(custom));
    }
    default_data_dir()
}

pub fn env_file_roots() -> Vec<PathBuf> {
    if IS_WINDOWS {
        let mut roots = Vec::new();
        if let Some(home) = home_dir() {
            roots.push(home);
        }
        for var in ["APPDATA", "LOCALAPPDATA"] {
            if let Some(base) = env::var_os(var).filter(|v| !v.is_empty()) {
                roots.push(PathBuf::from(base).join("openbox-game-launcher"));
            }
        }
        return roots;
    }
    if IS_MACOS {
        let Some(home) = home_dir() else {
            return Vec::new();
        };
        return vec![home, default_data_dir()];
    }
    let mut roots = Vec::new();
    if let Some(home) = home_dir() {
        roots.push(home.clone());
        roots.push(home.join(".config").join("openbox-game-launcher"));
    }
    roots
}

pub fn start_menu_programs_dir() -> Option<PathBuf> {
    if !IS_WINDOWS {
        return None;
    }
    let base = env::var_os("APPDATA").filter(|v| !v.is_empty())?;
    Some(
        PathBuf::from(base)
            .join("Microsoft")
            .join("Windows")
            .join("Start Menu")
            .join("Programs"),
    )
}

pub fn windows_install_dir() -> Option<PathBuf> {
    if !IS_WINDOWS {
        return None;
    }
    let base = env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty())?;
    Some(PathBuf::from(base).join("OpenBox"))
}

pub fn path_identity_fold(text: &str) -> String {
    if IS_MACOS {
        text.nfc().collect::<String>().to_lowercase()
    } else if IS_WINDOWS {
        text.replace('/', "\\").to_lowercase()
    } else {
        text.to_owned()
    }
}

pub fn display_name_for_file(name: &str) -> String {
    if IS_MACOS {
        name.nfc().collect()
    } else {
        name.to_owned()
    }
}

fn is_macos_system_link(component: &Path) -> bool {
    if !IS_MACOS {
        return false;
    }
    let Ok(target) = fs::read_link(component) else {
        return false;
    };
    let joined = component.parent().unwrap_or(Path::new("/")).join(target);
    let norm = normalize_lexical(&joined);
    let text = norm.to_string_lossy();
    MACOS_SYSTEM_LINK_ROOTS
        .iter()
        .any(|prefix| text.starts_with(prefix))
}

/// True for a symlink and, on Windows, for an NTFS directory junction.
///
/// `FileType::is_symlink()` is false for a junction, which redirects a write
/// exactly like a symlink. `fs::read_link` resolves both reparse tags (Rust
/// supports symlinks and mount points), so a successful read marks the
/// component as a link the user could have made. OneDrive placeholders and
/// other non-link reparse points are not readable this way and stay allowed.
fn is_link_component(path: &Path, meta: &fs::Metadata) -> bool {
    if meta.file_type().is_symlink() {
        return true;
    }
    IS_WINDOWS && fs::read_link(path).is_ok()
}

/// Return the first symlink component in `path` that a user could have created (ignoring macOS `/var`, `/tmp`, `/etc`).
pub fn user_symlink_component(path: &Path) -> Option<PathBuf> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    };
    let mut current = PathBuf::new();
    for (idx, comp) in abs.components().enumerate() {
        current.push(comp.as_os_str());
        if idx == 0 {
            continue;
        }
        let Ok(meta) = fs::symlink_metadata(&current) else {
            continue;
        };
        if !is_link_component(&current, &meta) {
            continue;
        }
        if idx == 1 && is_macos_system_link(&current) {
            continue;
        }
        return Some(current);
    }
    None
}

/// File privacy checks mirroring `platform_compat.py`.
pub fn file_is_private(meta: &fs::Metadata) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // SAFETY: `geteuid` has no preconditions and always succeeds.
        let euid = unsafe { libc::geteuid() };
        meta.uid() == euid && (meta.mode() & 0o077) == 0
    }
    #[cfg(windows)]
    {
        let _ = meta;
        true
    }
}

pub fn is_group_or_world_writable(meta: &fs::Metadata) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        (meta.mode() & 0o022) != 0
    }
    #[cfg(windows)]
    {
        let _ = meta;
        false
    }
}

pub fn owned_by_current_user(meta: &fs::Metadata) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // SAFETY: `geteuid` has no preconditions.
        let euid = unsafe { libc::geteuid() };
        meta.uid() == euid
    }
    #[cfg(windows)]
    {
        let _ = meta;
        true
    }
}

pub fn libretro_system_core_dir() -> String {
    if IS_MACOS {
        home_dir()
            .map(|h| {
                format!(
                    "{}/",
                    h.join("Library")
                        .join("Application Support")
                        .join("RetroArch")
                        .join("cores")
                        .display()
                )
            })
            .unwrap_or_default()
    } else {
        "/usr/lib/libretro/".to_owned()
    }
}

pub fn libretro_core_filename(name: &str) -> String {
    if IS_MACOS && let Some(stem) = name.strip_suffix(".so") {
        format!("{stem}.dylib")
    } else {
        name.to_owned()
    }
}

const MACOS_TOOL_PATHS: &[&str] = &[
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/opt/local/bin",
];

pub fn ensure_macos_tool_path(current_path: &str) -> String {
    if !IS_MACOS {
        return current_path.to_owned();
    }
    let sep = if IS_WINDOWS { ';' } else { ':' };
    let entries: Vec<&str> = if current_path.is_empty() {
        Vec::new()
    } else {
        current_path.split(sep).collect()
    };
    let mut prefix: Vec<&str> = MACOS_TOOL_PATHS
        .iter()
        .copied()
        .filter(|p| !entries.contains(p))
        .collect();
    if prefix.is_empty() {
        return current_path.to_owned();
    }
    prefix.extend(entries);
    prefix.join(&sep.to_string())
}

/// Apply macOS Homebrew/MacPorts `PATH` entries to the current process once at startup.
pub fn apply_macos_tool_path() {
    if !IS_MACOS {
        return;
    }
    let current = env::var("PATH").unwrap_or_default();
    let updated = ensure_macos_tool_path(&current);
    if updated != current {
        // SAFETY: Invoked single-threaded during early CLI startup before worker threads spawn.
        unsafe {
            env::set_var("PATH", updated);
        }
    }
}

pub fn macos_app_bundle_for(path: &Path) -> Option<PathBuf> {
    let candidate = resolve_non_strict(&expand_user(path));
    for ancestor in candidate.ancestors().skip(1) {
        if ancestor.extension().and_then(|e| e.to_str()) == Some("app")
            && ancestor.join("Contents").join("Info.plist").is_file()
        {
            return Some(ancestor.to_path_buf());
        }
    }
    None
}

/// Read a `Info.plist` as XML text, converting Apple's binary (`bplist00`) form.
///
/// Xcode-built bundles ship binary plists, and `fs::read_to_string` fails on
/// them with invalid UTF-8, hiding every native macOS emulator (RC-19).
fn read_plist_xml(path: &Path) -> Option<String> {
    let raw = fs::read(path).ok()?;
    if raw.starts_with(b"bplist") {
        let mut cmd = std::process::Command::new("/usr/bin/plutil");
        cmd.arg("-convert").arg("xml1").arg("-o").arg("-").arg(path);
        let out = crate::shell::run_command_timeout(
            cmd,
            std::time::Duration::from_secs(5),
            4 * 1024 * 1024,
        )
        .ok()?;
        if !out.status.success() {
            return None;
        }
        return String::from_utf8(out.stdout).ok();
    }
    String::from_utf8(raw).ok()
}

/// Resolve one XML entity reference to the text it stands for.
fn xml_entity_text(reference: quick_xml::events::BytesRef<'_>) -> String {
    if let Ok(Some(ch)) = reference.resolve_char_ref() {
        return ch.to_string();
    }
    match reference.into_inner().as_ref() {
        "amp" => "&".to_owned(),
        "lt" => "<".to_owned(),
        "gt" => ">".to_owned(),
        "quot" => "\"".to_owned(),
        "apos" => "'".to_owned(),
        other => format!("&{other};"),
    }
}

/// Extract `CFBundleExecutable` from a macOS `.app/Contents/Info.plist` file.
pub fn macos_app_executable(bundle: &Path) -> Option<PathBuf> {
    let plist_path = bundle.join("Contents").join("Info.plist");
    let xml = read_plist_xml(&plist_path)?;
    let mut reader = quick_xml::Reader::from_str(&xml);
    let mut in_key = false;
    let mut want_string = false;
    let mut in_string = false;
    let mut exec_name = String::new();
    let mut buf = Vec::new();
    loop {
        match reader.read_event_into(&mut buf) {
            Ok(quick_xml::events::Event::Start(e)) => match e.name().as_ref() {
                "key" => in_key = true,
                "string" if want_string => in_string = true,
                _ => {}
            },
            Ok(quick_xml::events::Event::Text(t)) => {
                let text: &str = t.as_ref();
                if in_key {
                    want_string = text.trim() == "CFBundleExecutable";
                } else if in_string {
                    exec_name.push_str(text);
                }
            }
            // quick-xml reports `&amp;` and friends as general references.
            // Dropping them silently corrupted executable names (RC-19).
            Ok(quick_xml::events::Event::GeneralRef(r)) => {
                let text = xml_entity_text(r);
                if in_key {
                    want_string = text.trim() == "CFBundleExecutable";
                } else if in_string {
                    exec_name.push_str(&text);
                }
            }
            Ok(quick_xml::events::Event::End(e)) => match e.name().as_ref() {
                "key" => in_key = false,
                "string" if in_string => break,
                _ => {}
            },
            Ok(quick_xml::events::Event::Eof) | Err(_) => break,
            _ => {}
        }
        buf.clear();
    }
    let name = exec_name.trim();
    if name.is_empty() || name == "." || name == ".." || name.contains('/') || name.contains('\\') {
        return None;
    }
    let executable = bundle.join("Contents").join("MacOS").join(name);
    if !executable.is_file() || !crate::shell::is_executable(&executable) {
        return None;
    }
    Some(executable)
}

pub fn macos_screenshot_command(dest: &Path) -> Option<Vec<String>> {
    if !IS_MACOS {
        return None;
    }
    Some(vec![
        "/usr/sbin/screencapture".to_owned(),
        "-x".to_owned(),
        dest.to_string_lossy().into_owned(),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    static TEMP_COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_root(tag: &str) -> PathBuf {
        let base = env::temp_dir().join(format!(
            "openbox-paths-{tag}-{}-{}",
            std::process::id(),
            TEMP_COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&base).expect("create temp root");
        base
    }

    #[test]
    fn resolve_non_strict_keeps_missing_tail() {
        let root = temp_root("missing-tail");
        let resolved_root = resolve_non_strict(&root);
        let target = root.join("missing").join("child.txt");
        assert_eq!(
            resolve_non_strict(&target),
            resolved_root.join("missing").join("child.txt")
        );
        fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn resolve_non_strict_collapses_parent_components() {
        let root = temp_root("lexical-parent");
        let resolved_root = resolve_non_strict(&root);
        let target = root.join("a").join("..").join("b.txt");
        assert_eq!(resolve_non_strict(&target), resolved_root.join("b.txt"));
        fs::remove_dir_all(&root).ok();
    }

    #[cfg(unix)]
    #[test]
    fn resolve_non_strict_dereferences_relative_symlink() {
        let root = temp_root("relative-link");
        let real = root.join("real");
        fs::create_dir_all(&real).expect("create real dir");
        std::os::unix::fs::symlink("real", root.join("link")).expect("create symlink");
        let resolved_real = resolve_non_strict(&real);
        assert_eq!(
            resolve_non_strict(&root.join("link").join("file.bin")),
            resolved_real.join("file.bin")
        );
        fs::remove_dir_all(&root).ok();
    }

    #[cfg(unix)]
    #[test]
    fn contained_path_rejects_parent_dir_behind_symlink() {
        let root = temp_root("symlink-parent");
        let outside = temp_root("symlink-outside");
        std::os::unix::fs::symlink(&outside, root.join("escape")).expect("create symlink");
        // `<root>/escape/missing/../payload` lexically looks contained but resolves
        // through `escape` to `<outside>/payload`.
        let result = contained_path(&root, &["escape/missing/../payload"]);
        assert!(result.is_err(), "expected escape rejection, got {result:?}");
        fs::remove_dir_all(&root).ok();
        fs::remove_dir_all(&outside).ok();
    }

    #[cfg(unix)]
    #[test]
    fn contained_path_rejects_broken_symlink_outside_root() {
        let root = temp_root("broken-link");
        let outside = temp_root("broken-outside");
        std::os::unix::fs::symlink(outside.join("missing"), root.join("broken"))
            .expect("create broken symlink");
        let result = contained_path(&root, &["broken"]);
        assert!(result.is_err(), "expected escape rejection, got {result:?}");
        fs::remove_dir_all(&root).ok();
        fs::remove_dir_all(&outside).ok();
    }

    #[cfg(unix)]
    #[test]
    fn macos_app_executable_decodes_xml_entities() {
        use std::os::unix::fs::PermissionsExt;
        let root = temp_root("plist-entities");
        let bundle = root.join("Dolphin.app");
        let contents = bundle.join("Contents");
        let macos = contents.join("MacOS");
        fs::create_dir_all(&macos).expect("create bundle");
        fs::write(
            contents.join("Info.plist"),
            r#"<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>Dolphin&amp;Co</string>
</dict>
</plist>
"#,
        )
        .expect("write plist");
        let exe = macos.join("Dolphin&Co");
        fs::write(&exe, b"#!/bin/sh\n").expect("write executable");
        fs::set_permissions(&exe, fs::Permissions::from_mode(0o755)).expect("chmod");
        assert_eq!(macos_app_executable(&bundle), Some(exe));
        fs::remove_dir_all(&root).ok();
    }

    #[cfg(unix)]
    #[test]
    fn read_plist_xml_fails_closed_on_binary_and_reads_xml() {
        let root = temp_root("plist-binary");
        // A binary plist that no available converter can read must fail
        // closed rather than hand back garbage bytes.
        let binary = root.join("Info.plist");
        fs::write(&binary, b"bplist00\x00\x01\x02").expect("write binary plist");
        assert_eq!(read_plist_xml(&binary), None);
        let text = root.join("text.plist");
        fs::write(&text, b"<plist/>").expect("write xml plist");
        assert_eq!(read_plist_xml(&text).as_deref(), Some("<plist/>"));
        fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn contained_path_accepts_plain_child() {
        let root = temp_root("plain-child");
        fs::create_dir_all(root.join("dir")).expect("create dir");
        let resolved = contained_path(&root, &["dir/file.txt"]).expect("contained child");
        assert!(resolved.ends_with(Path::new("dir/file.txt")));
        fs::remove_dir_all(&root).ok();
    }
}
